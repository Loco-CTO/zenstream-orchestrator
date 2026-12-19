# Accounts and playback access

## Password storage

Client and administrator passwords use Argon2id. On upgrade, the database wraps
each remaining legacy SHA-256 password digest in a salted Argon2id hash. The
same password still works, and the next successful password sign-in replaces
the wrapped hash with a direct Argon2id hash of the password. Existing sessions
continue to work.

Older Orchestrator versions cannot verify wrapped hashes. Before downgrading,
have affected users and administrators sign in or reset their passwords.

## Client session contract

Client authentication is implemented in `orchestrator/api/zenstream/client_routes.py` and `orchestrator/app/models/account.py`. Clients that opt into `refresh-v1` use short-lived access tokens with rotating refresh tokens, an idle lifetime, and an absolute session cap. Legacy sessions remain valid and upgrade on authenticated bootstrap; do not introduce a forced logout during migration. Device metadata is optional; a credentials-only login uses the account's legacy device record with an unknown device type.

Keep session behavior consistent across Web, Android and Desktop. Allow one refresh attempt after an access-token 401. Retry the protected request once. Clear local state only for definitive refresh 401/403 responses, and retain it for network or server failures. Cookie and encrypted mobile refresh-token storage remain client-specific.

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

## Initial video streaming quality

`GET /api/config` advertises `videoStreamingProfiles` when FFprobe and FFmpeg
with libx264/AAC are available. A client can explicitly choose one initial
profile via `videoStreamingProfile` on the video negotiation request. An old
client, a user choosing Original, or a conflicting manual override should omit
the field. The fixed profiles each produce one HLS rendition.

| Profile | Landscape box (portrait transposes) | H.264 target / VBV maxrate | AAC target |
| --- | --- | --- | --- |
| `video-480p-v1` | 854 × 480 | 1,000 / 1,250 kb/s | 128 kb/s |
| `video-720p-v1` | 1280 × 720 | 2,000 / 2,500 kb/s | 128 kb/s |

Explicit profiles always use HLS to avoid returning an original with unknown
instantaneous bitrate. They do not upscale and retain display aspect ratio.
Smaller client `maxWidth` and `maxHeight` constrain the encode further. A
positive `maxStreamingBitrate`, if supplied, must permit the fixed video
maxrate and the audio target if present. Those are encoder settings, not a
strict bandwidth ceiling; audio, multiplexing, and short bursts contribute to
actual traffic. Silent sources stay silent. Known HDR/Dolby Vision sources
require Original because these profiles do not perform HDR tone mapping.

Only a successful video profile response includes `videoStreamingProfile`,
`transport: "hls"`, `videoTargetBitrate`, and `videoEncoderMaxBitrate`. It
echoes the chosen `sourceId` and numeric `audioStreamId` (or null for silent
video); `audioTargetBitrate` is present only when audio is encoded. Subtitle
descriptors and existing subtitle handling remain on that same source. These
profiles do not add subtitle muxing or burn-in to HLS.

If the client cannot honor the profile, the request is direct-only or
conflicting, or the server returns an unavailable/at-capacity error, do not
silently request Original. Require a positive profile acknowledgment before
opening the returned media. Existing playback authorization, lease, worker
admission, and seek/cleanup behavior are unchanged.

## Adaptive video and mobile music quality

Servers advertise mobile quality options in `mobileStreamingProfiles`.
Clients send and verify the selected value in `mobileStreamingProfile`.
A server that supports video transcoding advertises `video-adaptive-v1`.
This opt-in profile serves a multivariant HLS playlist with up to 360p and
720p SDR H.264 renditions. A single FFmpeg worker encodes both with aligned
segment boundaries. The same session authorization covers the multivariant
playlist, each rendition playlist, and its segments. Seek and cleanup apply
to both renditions. The client selects the rendition as its measured
bandwidth changes. The negotiation echoes the profile without a single
video bitrate target.

`audio-96k-v1` offers a 96 kb/s AAC target using the same negotiated music
contract as the 128 kb/s Data Saver profile. These are encoder targets.
Transport overhead contributes to the actual data rate.

## Playback startup diagnostics

The existing local Orchestrator log emits a compact `playback_startup` record
with `stage`, `reason`, `mode`, `elapsed_ms`, and `correlation`. Each
authenticated negotiation that reaches the playback service emits a service
duration and outcome, excluding network transit, earlier authentication, and
queue time. Direct playback does not emit HLS stages.

For a new HLS session, the initial worker has one readiness outcome. The
first successful segment resolution is measured before handing the file to
the HTTP response, not after client download, buffering, or first frame.
If the segment wait fails before that success, at most one recognized
capacity, timeout, or worker error is recorded; later retries and segments do
not add more startup records. Initial worker and segment timings share the
monotonic time of HLS admission. A reused session retains its original
startup records rather than restarting its clock.

Correlations are opaque and work only within this server process. Records
exclude account, catalog, and raw session identifiers, paths, URLs, access
tickets, request metadata, and exception text. The records stay in the
existing rotating local log; there is no new endpoint or remote telemetry.

## Change and verification route

Start with `orchestrator/app/client_auth.py`, `orchestrator/app/playback.py`, the lease and session models, and `client_routes.py`. If changing public request or response behavior, refresh the curated OpenAPI snapshot and fixtures using `contracts/README.md`, then run the relevant server and client fixture checks.

## Playback worker capacity

The configured global and per-account transcode limits count live playback workers, not viewers or retained HLS segments. A seek can replace its own live worker once the old process has stopped. A session with only retained output must obtain capacity again to generate a missing segment. At capacity, already-published segments remain available and missing segments return a retryable 503; new negotiations still report 429. A zero limit remains unlimited.

## Playback viewer connection

Video players can negotiate `viewerControl: "socket-v1"` with `lease-v1` for
Direct Play and HLS. Direct Play viewers have no media worker. Orchestrator
also acknowledges `viewerTracking: "hls-v1"` when it binds an HLS media lease
to a viewer. Segment responses refresh that viewer's activity, including when
several viewers share a worker.

For online playback, Web (including Desktop) and Android open `/api/ws/playback/viewers/{viewer_id}` with the usual
socket ticket for the auth session that negotiated playback. With the socket
open, administrators can pause or resume the viewer even when media requests
stop. The socket sends `ready`, followed by `commands` messages with pending
commands. Clients send the current playhead and pause state on player events
and during normal progress checkpoints, and acknowledge remote commands over
the socket. Continue Watching still uses the authenticated progress endpoint
and the player's actual position. The server advertises the socket keepalive
interval on readiness, then sends periodic pings. Clients reply with live
player state and use the existing HTTP viewer heartbeat if the socket is
unavailable or unresponsive. A fresh, authenticated state update can restore a
viewer that expired within five minutes of its last activity. Explicitly ended
viewers stay closed. SyncPlay room presence uses its own connection.
