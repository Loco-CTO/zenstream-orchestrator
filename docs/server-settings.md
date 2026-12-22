# Server settings and installation recovery

## Before upgrading

Stop all processes writing to the installation. Back up the complete metadata directory, the deployment configuration and the exact original `SECRET_KEY`. Keep backups restricted to the server operator. The Windows launcher manages its own protected copy of the key. Keep that profile and its Windows account available.

Keep the same `METADATA_PATH`, library mounts and public server address. The existing SQLite file is `orchestrator.db`. For Docker the host metadata directory maps to `/app/sqlite`. Check that the mount contains the expected file **before** starting an upgrade.

For a stronger check, read `SELECT instance_id FROM offline_server WHERE id=1` on the stopped original installation (revision 0064 or later) and pin that value in the deployment as `ZENSTREAM_EXPECTED_INSTANCE_ID`. A pinned deployment refuses to create a new database or accept a different server. Do not set the pin before the first installation. An entirely empty replacement mount is indistinguishable from a new installation without an external pin.

## Startup and rollback

The server checks the deployment secret, serializes initialization, inspects the schema and offline identity and tries to decrypt existing metadata credentials before migration. It never generates a replacement secret. With no saved provider credentials there is no legacy ciphertext against which to check the key. Keep the original key even then.

Before upgrading an existing database, SQLite creates a consistent snapshot under `backups/before-server-settings-*.db` in the metadata directory. Allow disk space for a full database copy and SQLite maintenance. Verify the backup and retain it until the upgrade is accepted. Snapshots contain private account data. They do not include the deployment secret, media or generated files.

Revision `0077_server_settings` adds singleton installation metadata and a key/value settings table. It keeps the existing `offline_server.instance_id` and records it in `.zenstream-instance` for subsequent mount checks. Existing administrator and media accounts, access grants, encrypted provider records, library IDs, download reservations and playback settings retain their existing owners. Startup does not schedule a forced rematch or reset device data.

If startup rejects the installation, stop the service and verify the original database, secret, marker and mount together. Do not delete the marker, remove the pin or initialize a blank database to bypass recovery. A partially completed first install without an administrator requires operator recovery. Before any new writes, rollback can restore the stopped pre-upgrade directory, matching key, previous configuration and matching application version together. Keep the failed installation separately. After new writes, reconcile them before restoring any older snapshot.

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
    "corsOrigins": ["https://player.example.org"],
    "neteaseLyrics": true,
    "utaiteMetadata": false
  }
}
```

| Key | Deployment override | Default | Applied |
| --- | --- | --- | --- |
| `publicWebUrl` | `ZENSTREAM_PUBLIC_WEB_URL` | Empty | Restart |
| `corsOrigins` | `CORS_ORIGINS` | No extra origins in native mode | Restart |
| `neteaseLyrics` | `ZENSTREAM_NETEASE_LYRICS` | Enabled | Next lookup |
| `utaiteMetadata` | `ZENSTREAM_UTAITE_METADATA` | Disabled | Next lookup |

The first successful import seeds missing values from valid environment settings. Explicit overrides remain authoritative while present. Removing an override restores the stored value, including the original import. The settings API reports the desired network configuration. Browser authorization and the public URL switch together at restart. Existing development origins still apply. Compose retains its historical localhost CORS override. Remove the corresponding environment entry from an independently managed deployment to delegate it to SQLite. Values supplied by the Windows launcher remain launcher-managed.

Use the existing `/api/admin/playback/settings` endpoint for transcoding and trickplay. Saved playback limits continue to take priority over the `MAX_TRANSCODES` and `MAX_TRANSCODES_PER_USER` defaults. Ports, mounts, proxy trust, worker counts, FFmpeg binaries and secrets stay in deployment configuration. API keys remain encrypted in the existing provider store.

## Compatibility checks

Run `python -m unittest discover -s orchestrator/test -p 'server_settings_test.py'` with the backend import path configured. The tests build a disposable revision 0076 installation, seed representative data and compare it after startup, restart and interrupted migration. The generated OpenAPI and client fixtures must also pass the [contract checks](../contracts/README.md).

For client upgrade testing, keep the original address and sign in with the same account. Verify the existing `offline-v1` server identity through `GET /api/offline/capabilities`. Android Room profiles use the instance and account. Desktop profiles can also include the normalized upstream address. With a saved movie, music playlist, partially transferred file and pending local progress, verify that the library remains visible, offline playback still works and reconnect resumes synchronization before changing hostnames or ports.
