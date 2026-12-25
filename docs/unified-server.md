# Install ZenStream Server 1.13

Use [ZenStream downloads](https://zenstream.dev/) and the matching [Orchestrator release](https://github.com/Loco-CTO/zenstream-orchestrator/releases/tag/v1.13.0) once published. Check each file against the official release SHA-256 digest before running it. Never use a script or checksum from an untrusted mirror. The server runs locally. No ZenStream account or remote update agent is required.

## Windows x64

Choose `ZenStream-Orchestrator-Setup-1.13.0-x64.exe` for installation or `ZenStream-Orchestrator-Portable-1.13.0-x64.exe` for an executable that extracts at launch. Both include Python, Node, FFmpeg, the player and administration. Allow space for extraction and the per-user runtime. Portable still uses the Windows user's launcher profile and persistent metadata directory. Moving the EXE alone does not move the server.

Run as your usual user. In the launcher confirm the host, port and writable metadata directory, save the secret securely, start the server and follow setup. Select the actual movie folder. Use **Open ZenStream** or visit http://127.0.0.1:9088/ with your configured port. Use the Logs tab on failure. Free the configured port or choose another, check permissions and repair missing bundled files from the verified installer. Stop through the launcher before replacing files.

## Docker on Linux amd64

Use Docker Compose 2.24.4+ with Linux containers. Download only `compose.server.yaml` to a dedicated directory. It pulls Orchestrator and Web from GHCR at `v1.13.0` with Caddy 2 Alpine. Create the media and separate writable metadata directories first. In the same directory create a private `.env` readable only by the operator. For a **new** installation only, generate a secret with `openssl rand -hex 32` and substitute it below.

For Preview, use the Compose file attached to the same prerelease as the server. It pins both images to that exact RC. Run it against a separate copy of your stopped server data. To return to 1.12.1, restore that stopped-server backup before restarting the older server.

```dotenv
SECRET_KEY=replace-this-before-starting
LIBRARY_PATH=/srv/movies
METADATA_PATH=/srv/zenstream/data
```

```sh
docker compose -f compose.server.yaml config --quiet
docker compose -f compose.server.yaml pull
docker compose -f compose.server.yaml up -d --wait
```

Open http://127.0.0.1:9086/ locally. For remote hosts tunnel the loopback port or configure HTTPS first. Read the one-time code from `.zenstream-setup-code` in the host metadata directory. Claim the administrator, add `/media` or a child folder and finish setup. Create an invitation in administration and register a viewer to play scanned media at `/`. Restart an unclaimed server for a new code after expiry. Inspect `docker compose -f compose.server.yaml logs` if startup fails. Stop with `docker compose -f compose.server.yaml down`. Metadata, configuration and identity persist on the host.

Keep the gateway private. For an HTTPS-only external proxy set `ZENSTREAM_PROXY_SCHEME=https`, preserve Host, path, queries, WebSocket upgrades and Range, and route the entire origin to the gateway. Replace untrusted forwarding headers at the edge. Allow long streaming requests. Retain the exact public origin in `ZENSTREAM_PUBLIC_WEB_URL` and any existing CORS allowlist. Keep internal ports private. Preserve old client hostnames and API routes when moving from split origins. Never send local media traffic through zenstream.dev.

## Upgrade and rollback from 1.12.1

Stop writers first. Save the entire metadata directory including hidden files, database sidecars and artwork, launcher profile, environment, keys, proxy configuration, previous binaries and image digests. Test on a private copy. Never rotate the secret, point at an empty directory or run both versions against one database. If an existing installation asks for a new claim, stop and check mounts and profile before proceeding.

- Installed Windows users upgrade in place under the same account and installation path. Portable users retain the old EXE and run the replacement with the same profile. Keep the metadata path, media paths, secret and port unchanged.
- For separate Docker services stop the old stack, retain the database bind or map the original external volume at `/app/sqlite` and reproduce **every** original container-side library path with read-only mounts. Retain existing environment overrides and proxy origins. Review the effective mounts privately before starting. If the existing proxy must continue serving separate origins, keep the standalone services until routing has been verified.
- Check existing administrator and viewer cookies, identity, settings, media and client playback before reopening traffic. A changed origin can require sign-in. For a full downgrade stop the new server and restore the complete pre-upgrade snapshot, original binaries or images and routes together. Later writes need separate recovery. Never run an older server against migrated data.

## Updating only the player

Compare `/api/version` and `/zenstream-web.json`. Use only official stable 1.13.x players for stable 1.13.x servers with API 2. Keep the same origin and backend. Check both sessions and playback after restarting. A server release is required for incompatible changes.

On Windows stop the launcher. Obtain the release's verified `update-player.ps1` and `ZenStream-Web-<version>-win-x64.zip`. Use the existing Electron user data directory containing the launcher settings, separate from the metadata folder. Run as the launcher user, supplying the independently trusted release digest.

```powershell
./update-player.ps1 -Profile $launcherDirectory -Archive $downloadedZip -Sha256 $officialDigest
```

Stable servers accept stable players from the 1.13 line. For an RC server, pass its full version, for example `-ServerVersion '1.13.0-rc.1'`, and use a player archive with that exact version.

The script checks the archive before extraction and atomically selects a new directory. The server verifies the player at startup and can fall back to its bundle. To recover stop the launcher, run `./update-player.ps1 -Profile $launcherDirectory -Rollback` and restart. Staged directories remain on disk.

On Docker save any current override. Copy the official Web image digest from the verified release into `compose.player.yaml` and retain that file in future Compose commands.

```yaml
services:
  player:
    image: ghcr.io/loco-cto/zenstream@sha256:REPLACE_WITH_OFFICIAL_DIGEST
```

```sh
dc() { docker compose -f compose.server.yaml -f compose.player.yaml "$@"; }
dc pull player
dc stop gateway
dc up -d --wait --no-deps player && dc up -d --wait gateway
```

The gateway stays offline until the new player passes the API, version and origin checks. On failure restore the saved override and repeat the last command. To return to the original pair omit the override and run `docker compose -f compose.server.yaml up -d --wait`. Do not change the server data for a player rollback.

## Optional source deployment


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

From the repository root, with FFmpeg, Python, Node and Playwright Chromium in the paired Web checkout, run `python scripts/smoke-distribution.py ../zenstream windows` after staging the packaged runtime. For Docker use `docker` instead of `windows` with local candidate images named `zenstream-task2-api:1.13.0` and `zenstream-task2-player:1.13.0`. The harness creates temporary media, claims an isolated installation and checks browser playback. Run `python scripts/smoke-unified.py --release --web ../zenstream --images zenstream-task2-api:1.13.0 zenstream-task2-player:1.13.0` for session and identity checks.

From Orchestrator, run `python scripts/smoke-unified.py --web ../zenstream`. It uses a random Compose project and loopback port, disposable mounts, a generated secret and an empty environment file. It builds images and removes the test stack on exit. To reuse previously built local images, add `--images API_IMAGE WEB_IMAGE`. For an upgrade rehearsal, also pass `--previous-api PHASE5_IMAGE` to seed the disposable database using an earlier local image. The script signs the fixture viewer in explicitly on Phase 5 because registrations there could issue an unusable cookie. Existing users with this issue can sign in normally. No prior tokens are extended. Add `--desktop ../zenstream-desktop` with Node installed to exercise the Desktop discovery function. Add `--browser` with Python Playwright and Chromium installed to open both interfaces and sign in after recreation.

The check verifies API discovery, separate JavaScript assets, first claim, library creation, settings persistence, pinned backend recreation and administrator and viewer session continuity, including the offline server UUID. Run the backend migration and offline suites as well. Physical Android upgrades, packaged Desktop upgrades and external HTTPS are separate checks.
