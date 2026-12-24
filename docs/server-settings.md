# Server settings and installation recovery

## Before upgrading

Stop all processes writing to the installation. Back up the complete metadata directory, the deployment configuration and the exact original `SECRET_KEY`. Keep backups restricted to the server operator. The Windows launcher manages its own protected copy of the key. Keep that profile and its Windows account available.

Keep the same `METADATA_PATH`, library mounts and public server address. The existing SQLite file is `orchestrator.db`. For Docker the host metadata directory maps to `/app/sqlite`. Check that the mount contains the expected file **before** starting an upgrade.

For a stronger check, read `SELECT instance_id FROM offline_server WHERE id=1` on the stopped original installation (revision 0064 or later) and pin that value in the deployment as `ZENSTREAM_EXPECTED_INSTANCE_ID`. A pinned deployment refuses to create a new database or accept a different server. Do not set the pin before the first installation. An entirely empty replacement mount is indistinguishable from a new installation without an external pin.

## Administrator dashboard

Open `/admin/` on the Orchestrator origin. Legacy `/web/dashboard/` bookmarks redirect to the matching admin page with query parameters and the same administrator cookie. Older exports still serve their original pages. Forward both prefixes, `/icons/` and `/api/` to Orchestrator. The new dashboard loads chunks from `/web/_next/`. Standalone Orchestrator retains `/_next/` for older dashboards. On the [unified gateway](unified-server.md) the player owns `/_next/`. Deploy the complete frontend export alongside the server.

Root administrators can open **Server settings** at `/admin/settings/`. Edit the public web URL, allowed browser origins or playback session idle timeout, then select **Review changes** and **Save changes**. Changes to network settings require a server restart. Environment overrides appear read-only. If another administrator saves first, copy your edits before discarding and reloading. The server rejects stale revisions.

## First-run setup

A new installation opens the wizard at `/admin/setup/`. Old setup and sign-in bookmarks redirect to the corresponding admin pages when installed. The existing `/web/` entry point continues to serve sign-in for configured servers. Use a trusted local connection or HTTPS. Restrict the metadata directory to the server operator, including its Windows ACLs and Docker host permissions.

For Docker or a native install, open the hidden `.zenstream-setup-code` file inside the metadata directory on the host. Paste the one-time code into the setup form. The server stores a digest in SQLite, accepts the code for 15 minutes and invalidates it atomically with administrator creation. A restart retains an unexpired code and replaces an expired one. Keep the file out of support reports. No generated administrator password is printed.

Choose a name of 1–64 ASCII letters, digits, dots, underscores or hyphens. Use a password of 12–128 printable ASCII characters with no outer spaces. These limits apply only to newly claimed accounts and keep the sign-in compatible with the existing HTTP headers. Save the password before continuing.

The Windows launcher uses its local metadata path to read the code in the main process. The renderer never receives it. The launcher uses a temporary session restricted to the loopback server, confirms setup on the server before saving local completion and signs out. A pending older launcher profile can still use its protected bootstrap credentials. Existing completed launcher profiles retain normal startup.

After claiming, sign in with the chosen administrator to resume on another device or after closing the wizard. Connect an existing physical media folder and confirm the library. The scan runs asynchronously. Configure provider credentials and viewer accounts from the dashboard when ready.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/setup/status` | Public state and flags only |
| `POST /api/setup/claim` | Exchange a local code and chosen credentials for the first root session |
| `GET /api/admin/setup` | Read progress and first library as root |
| `PATCH /api/admin/setup` | Save the library or review step as root |
| `POST /api/admin/setup/complete` | Finish after connecting a library, safe to retry |

The claim endpoint requires an accepted origin and allows eight attempts per client address per minute. Administrator sign-in allows 30 attempts per address per minute. Both respond with HTTP 429 when limited. A completed installation cannot return to the claim flow through the API.

## Startup and rollback

The server checks the deployment secret, serializes initialization, inspects the schema and offline identity and tries to decrypt existing metadata credentials before migration. It never generates a replacement secret. With no saved provider credentials there is no legacy ciphertext against which to check the key. Keep the original key even then.

Before upgrading an existing database, SQLite creates a consistent snapshot under `backups/before-server-settings-*.db` in the metadata directory. Allow disk space for a full database copy and SQLite maintenance. Verify the backup and retain it until the upgrade is accepted. Snapshots contain private account data. They do not include the deployment secret, media or generated files.

Revision `0077_server_settings` adds singleton installation metadata and a key/value settings table. It keeps the existing `offline_server.instance_id` and records it in `.zenstream-instance` for subsequent mount checks. Existing administrator and media accounts, access grants, encrypted provider records, library IDs, download reservations and playback settings retain their existing owners. Startup does not schedule a forced rematch or reset device data.

If startup rejects the installation, stop the service and verify the original database, secret, marker and mount together. Do not delete the marker, remove the pin or initialize a blank database to bypass recovery. Revision `0078_server_setup` marks existing installations ready. Only a verified fresh database receives an unclaimed setup record. A database missing its administrator without that explicit record requires operator recovery. Before any new writes, rollback can restore the stopped pre-upgrade directory, matching key, previous configuration and matching application version together. Keep the failed installation separately. After new writes, reconcile them before restoring any older snapshot.

## Server preferences

Only root administrators may use these endpoints. Existing administrator cookies and legacy headers continue to work. Mutations require an accepted request origin.

| Request | Result |
| --- | --- |
| `GET /api/admin/settings` | Current revision, saved or overridden values, source, editability and restart flags |
| `POST /api/admin/settings/validate` | Preview the same change without writing it |
| `PATCH /api/admin/settings` | Save one atomic change against the supplied revision |
| `GET /api/admin/settings/restart-required` | Names of pending network settings |

Use the revision from the latest read. A stale revision returns HTTP 409. Unknown keys, externally managed values and invalid types return HTTP 422. Reload after a conflict. Example request body

```json
{
  "revision": 0,
  "settings": {
    "publicWebUrl": "https://media.example.org",
    "corsOrigins": ["https://player.example.org"]
  }
}
```

| Key | Deployment override | Default | Applied |
| --- | --- | --- | --- |
| `publicWebUrl` | `ZENSTREAM_PUBLIC_WEB_URL` | Empty | Restart |
| `corsOrigins` | `CORS_ORIGINS` | No extra origins in native mode | Restart |

The first successful import seeds missing values from valid environment settings. Explicit overrides remain authoritative while present. Removing an override restores the stored value, including the original import. The settings API reports the desired network configuration. Browser authorization and the public URL switch together at restart. Existing development origins still apply. Compose retains its historical localhost CORS override. Remove the corresponding environment entry from an independently managed deployment to delegate it to SQLite. Values supplied by the Windows launcher remain launcher-managed.

Use the existing `/api/admin/playback/settings` endpoint for transcoding and trickplay. Saved playback limits continue to take priority over the `MAX_TRANSCODES` and `MAX_TRANSCODES_PER_USER` defaults. Ports, mounts, proxy trust, worker counts, FFmpeg binaries and secrets stay in deployment configuration. API keys remain encrypted in the existing provider store.

Manage provider enablement in **Admin → Providers**. Migration `0079_provider_enablement` imports the previous effective NetEase setting and Deezer portrait setting. UtaiteDB stays enabled only when its previous text and portrait settings were both enabled. With partial authorization it is disabled and its card explains what enabling it now includes. Previous cached metadata, artwork and credentials stay on disk. The legacy `ZENSTREAM_NETEASE_LYRICS` and `ZENSTREAM_UTAITE_METADATA` values are read once during migration. Keep existing values available for the first upgraded startup, then remove them. A stopped pre-upgrade backup restores the original split settings if rollback is required.

Set metadata provider and artwork request timeouts under **Server settings → Metadata request limits**. Both default to 20 seconds and accept values from 3 to 60 seconds. Restart the server to apply changes to existing provider connections. Existing environment values remain authoritative while configured. An in-range override seeds a missing stored value on startup, including for existing installations. Clearing the override delegates the field to the persisted setting. In the Windows launcher, clear the corresponding advanced field and restart the server. New launcher profiles leave both fields empty.

## Compatibility checks

Run `python -m unittest discover -s orchestrator/test -p 'server_settings_test.py'` with the backend import path configured. The tests build a disposable revision 0076 installation, seed representative data and compare it after startup, restart and interrupted migration. The generated OpenAPI and client fixtures must also pass the [contract checks](../contracts/README.md).

For client upgrade testing, keep the original address and sign in with the same account. Verify the existing `offline-v1` server identity through `GET /api/offline/capabilities`. Android Room profiles use the instance and account. Desktop profiles can also include the normalized upstream address. With a saved movie, music playlist, partially transferred file and pending local progress, verify that the library remains visible, offline playback still works and reconnect resumes synchronization before changing hostnames or ports.

## Administration map and deployment settings

After creating the first library, review optional settings and providers in separate tabs or finish with defaults. The overview offers a player link for a configured public URL or an HTML player at the same origin. Create a viewer account through Users or Invites. Administrator authentication stays separate.

Under /admin, Libraries manages paths, access and scanning. Jobs handles scheduled work. Storage, Downloads, Devices and the overview cover diagnostics and maintenance. Administrators, Users, Invites and Profile manage access. Playback and Intro & Outro cover playback policy. Metadata retains refresh controls. Providers owns plugin consent, configuration and credential validation, including NetEase and UtaiteDB switches. Calendar, Webhooks, Bazarr and Lumi retain their own pages. The player keeps personal preferences. The launcher retains local process controls and first-run API integration. Backups and server package updates remain operator tasks. Do not grant the web process shell access.

### Environment inventory

* Bootstrap — SECRET_KEY protects credentials. Preserve its exact value, METADATA_PATH and the database together. LIBRARY_PATH is the host mount in Compose. Preserve container paths and permissions. ZENSTREAM_EXPECTED_INSTANCE_ID can pin the installation. TRUSTED_PROXY_IPS and ZENSTREAM_PROXY_SCHEME control proxy trust and transport. Limit them to trusted infrastructure.
* Runtime — PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS takes effect at the next use. CORS_ORIGINS and ZENSTREAM_PUBLIC_WEB_URL require restart. Explicit environment values lock edits, followed by stored values and then defaults. Remove an override and restart to expose the saved value. The playback timeout defaults to 45 seconds. Existing numeric overrides retain clamping to 15–3600 seconds and malformed input falls back to 45. Dashboard writes outside the range are rejected. MAX_TRANSCODES and MAX_TRANSCODES_PER_USER only supply initial playback defaults.
* Deployment — ORCHESTRATOR_HOST, ORCHESTRATOR_PORT, ORCHESTRATOR_MEMORY_LIMIT, ZENSTREAM_BIND, ZENSTREAM_PORT, ZENSTREAM_IMAGE, ZENSTREAM_WEB_CONTEXT, HOSTNAME and PORT select process bindings, resources and images. Check host ports before launch. FFMPEG_PATH and FFPROBE_PATH must point to executables inside the running environment.
* Capacity and diagnostics — ZENSTREAM_LOG_LEVEL, METADATA_ROOT_WORKERS, METADATA_FETCH_WORKERS, METADATA_ASSET_WORKERS, MUSIC_SCAN_TAG_WORKERS, FOREGROUND_WORKERS, CONTROL_WORKERS, CONTROL_QUEUE, AUTH_WORKERS, AUTH_QUEUE, HLS_WAIT_WORKERS, HLS_WAIT_QUEUE, METADATA_PROVIDER_TIMEOUT_SECONDS, METADATA_IMAGE_TIMEOUT_SECONDS, OFFLINE_PREPARED_MAX_BYTES and RESOURCE_RETENTION_DAYS are process settings. Restart after changes.
* Split deployment compatibility — ZENSTREAM_SAME_ORIGIN selects the unified player. ZENSTREAM_ORCHESTRATOR_URL, NEXT_PUBLIC_ZSO_URL and NEXT_PUBLIC_ORCHESTRATOR_API_URL support separate origins or builds. Keep existing split overrides until the gateway serves both clients and API. Public build variables must never contain credentials.
* Development and launcher — NODE_ENV, NEXT_ALLOWED_DEV_ORIGINS, USE_RELOADER, VITE_DEV_SERVER_URL, ZENSTREAM_DESKTOP, ZENSTREAM_BACKEND_EXECUTABLE, ZENSTREAM_PYTHON and LOCALAPPDATA belong to builds or local processes. No new environment keys are required. Legacy theme settings have no dashboard control. Leave old data intact.

## Effective settings on upgrade

An explicit environment override wins over a saved dashboard value, then the application default applies. Remove the override and restart to restore dashboard editing. Initial import may have saved the previous effective value. Check the value in /admin/settings/ after restarting.

New Windows profiles leave the idle timeout blank. Historical launcher profiles cannot distinguish an explicit 45 from an older generated 45. Keep that value until the operator clears the field in the launcher and restarts the service.

Unified Compose passes through optional tuning values when set, including PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS, TRUSTED_PROXY_IPS, ZENSTREAM_LOG_LEVEL, OFFLINE_PREPARED_MAX_BYTES, RESOURCE_RETENTION_DAYS, FOREGROUND_WORKERS, CONTROL_WORKERS, AUTH_WORKERS, AUTH_QUEUE, CONTROL_QUEUE, HLS_WAIT_WORKERS, HLS_WAIT_QUEUE, MUSIC_SCAN_TAG_WORKERS, METADATA_ROOT_WORKERS, METADATA_FETCH_WORKERS, METADATA_ASSET_WORKERS, METADATA_PROVIDER_TIMEOUT_SECONDS, METADATA_IMAGE_TIMEOUT_SECONDS. Compare the effective settings with the old service before stopping it. Validate with docker compose -f compose.server.yaml config --quiet. Do not copy host-only media executable paths into Linux containers. Retain the existing secret, mounted metadata, media locations and production origin.
