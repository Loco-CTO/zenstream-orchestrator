# ZenStream 1.13 coordinated release acceptance

The official site at [zenstream.dev](https://zenstream.dev/) hosts [documentation](https://zenstream.dev/docs/), [downloads](https://zenstream.dev/download/) and [release history](https://zenstream.dev/download/archive/). GitHub Releases owns published tags, release notes, assets and checksums. A product page supports a version fragment such as `/download/android/#v1.13.0`. Product paths are web, android, desktop, installer, portable and docker. The last three use the Orchestrator release.

## Unified distribution gates

- [ ] Match deploy/web-revision.txt to the released Web image and Windows bundle. Verify all five checksums and the draft seal.
- [ ] On clean x64 Windows install and launch both artifacts without developer tools, then repeat over 1.12.1 with custom paths. Check occupied port, missing runtime, child crash recovery and process cleanup.
- [ ] Pull the published images on amd64 without source. Check fresh and split-origin upgrade, backup restore and old client sessions.
- [ ] Exercise root setup, linked libraries, direct refresh, cookies, WebSockets, HLS, byte ranges and service worker behind trusted public TLS.
- [ ] Replace only Web on each platform. Verify mismatch rejection, rollback and session continuity across two distinct builds.

## Before releasing

- [ ] Build all four products at the reviewed revisions. Rebuild Desktop with the exact Web SHA. Refresh checksums and Desktop update metadata after packaging. Windows signing is optional. Label unsigned Windows builds accurately.
- [ ] Android production signing is mandatory. Compare the APK signer with the published 1.12.1 signer or verify the authorized signing lineage. Upgrade in place on a physical device with offline media and pending sync. Never uninstall to bypass a key mismatch.
- [ ] Rehearse server upgrades and rollback with a backed-up database, media mounts, secret, identities, credentials, sessions and progress. Exercise installed Windows, portable and persistent Docker deployments. Test previous Web and Android clients against the new server.
- [ ] Check both Android engines through mini-player replacement and stream/download transitions, overlay visibility, track availability, search navigation, provider policy and offline artwork. Record unresolved scope decisions before sign-off.
- [ ] Test Desktop profile upgrades and offline playback, ARM64 Web on hardware, Safari HLS, seeking, subtitles, reverse proxy HTTPS and WebSockets. Trace media, cookies, authorization, setup codes and library URLs to the configured server only.
- [ ] Verify legacy Android GitHub stable and preview responses and asset names. Keep the existing Desktop GitHub feed and signed-patch policy. Unsigned and cross-minor Windows upgrades use the installer. Web and Docker upgrades are operator actions.
- [ ] In zenstream-site run `node scripts/sync-releases.mjs --check` and the site checks. Verify publication notification credentials in each product repository or allow for hourly reconciliation. Confirm the default branch has the notification workflow and deploy the site changes before relying on new release links.

## After separately approved publication

- [ ] Verify stable and RC separation, release notes, artifact hashes and download links against GitHub. Check [schema 1](https://zenstream.dev/releases.json), both site locales, product tag links, archive and documentation. Do not advertise a version before its assets exist.
- [ ] Verify the notification and site deployment jobs. If a refresh fails, run the site release sync and site checks against main. Check that the old application update endpoints still work and that the public website never becomes a player API origin.

## Metadata and artwork

- [ ] Compare a restored 1.12.1 copy before and after upgrade, including keys, disabled choices, aliases, corrections, provider links, artwork hashes and existing downloads. Test rollback on a copy.
- [ ] Verify fresh setup emits no optional music lookups. Exercise enable, test, rotate, disable and clear with authorized accounts. Check redaction, denial for non-admins and request traces on retries.
- [ ] Scan real tagged media with and without external services. Verify matching, refresh, missing and stale images, cross-user isolation and rate limits.
- [ ] Rebuild Desktop with the pinned Web revision. Check authenticated artwork and offline fallback on Desktop and Android after restart without connectivity. Keep licensed portrait exclusions.

## Central administration

- [ ] On a fresh gateway and Windows launcher, resume claim after restart, configure a library and optional providers, finish and open the player. Repeat with defaults.
- [ ] Upgrade a copy of 1.12.1 with the original secret and mounts. Verify admin cookies, viewer isolation, library permissions, credentials and identity. Test legacy job and library bookmarks.
- [ ] Check live timeout edits, locked overrides, rejected writes and network restart behavior. Check port conflicts, inaccessible media, unavailable codecs, redacted logs, graceful shutdown and backup recovery.
