# Accounts and playback access

## Client session contract

Client authentication is implemented in `orchestrator/api/zenstream/client_routes.py` and `orchestrator/app/models/account.py`. Clients that opt into `refresh-v1` use short-lived access tokens with rotating refresh tokens, an idle lifetime, and an absolute session cap. Legacy sessions remain valid and upgrade on authenticated bootstrap; do not introduce a forced logout during migration.

Keep session behavior consistent across Web and Android: one refresh attempt after an access-token 401, retry the protected request once, clear local state only for definitive refresh 401/403 responses, and retain it for network or server failures. Cookie and encrypted mobile refresh-token storage remain client-specific.

## Playback capabilities

Playback access is separate from account, resource, and artwork access. Signed playback tickets or `lease-v1` leases are short-lived media capabilities bound to the authorized session and playback target. A lease stores only a hash and is bound to the auth session, entity, source, and optional transcode session.

When a client and server negotiate leases, renew the active lease without changing the media URL's access value or preparing a replacement source. Keep signed-ticket renewal as the fallback when the server does not advertise lease support. Clients that do not opt in retain the legacy ticket contract.

Apply grants before returning catalog, playback, offline, artwork, or resource data. Do not reuse one capability class to authorize another.

## HLS wait capacity

Playlist and ready-segment lookups use the regular control workers. A request for a segment that has not been published yet uses a separate bounded wait lane so it does not take up control capacity while FFmpeg produces the bytes. Set `HLS_WAIT_WORKERS` or `HLS_WAIT_QUEUE` to tune this lane; they default to the control-worker and control-queue limits (8 and 32 by default). When the wait lane fills, excess missing-segment requests return 503 with `Retry-After: 1`. These limits cover HTTP waits, not the number of FFmpeg transcodes.

## Audio Data Saver

`GET /api/config` lists Data Saver in `audioStreamingProfiles` only when
the playback tools are installed and FFmpeg can encode AAC. A client that explicitly opts in sends
`audioStreamingProfile: "data-saver-v1"` to playback negotiation for an
audio-only music track. Requests without the profile retain existing playback
behavior. Video, SyncPlay, and offline downloads do not use this profile.

A known compatible single-stream original at or below 128 kb/s can stay
direct. Otherwise, Data Saver produces audio-only HLS with a 128 kb/s AAC
encoder target. Container and transport overhead make the total transfer rate
higher than that target. Attached cover art is not a video stream for this
decision. Keep `sourceId` and the numeric `audioStreamId` together.

Only a successful opt-in response echoes `audioStreamingProfile` and
`transport` (`direct` or `hls`); `audioTargetBitrate` appears only for HLS.
A client should require the expected acknowledgment and must not silently
retry without the profile when FFmpeg, capacity, or source compatibility
prevents honoring it. `directPlayOnly` does not permit a transcode. An
explicit audio transcode can still request the Data Saver target; omit the
profile to use a conflicting manual override.

## Change and verification route

Start with `orchestrator/app/client_auth.py`, `orchestrator/app/playback.py`, the lease and session models, and `client_routes.py`. If changing public request or response behavior, refresh the curated OpenAPI snapshot and fixtures using `contracts/README.md`, then run the relevant server and client fixture checks.

## Playback worker capacity

The configured global and per-account transcode limits count live playback workers, not viewers or retained HLS segments. A seek can replace its own live worker once the old process has stopped. A session with only retained output must obtain capacity again to generate a missing segment. At capacity, already-published segments remain available and missing segments return a retryable 503; new negotiations still report 429. A zero limit remains unlimited.
