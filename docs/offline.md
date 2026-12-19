# Offline access

## Ownership

`offline-v1` routes live in `orchestrator/api/zenstream/offline_routes.py`. Account reconciliation and download selection, preparation, delivery, and metadata reconciliation are split across `orchestrator/app/account_sync.py` and the `offline_*.py` services.

Keep selection and preparation persistent and bounded. Apply account grants before returning catalog records or offline media assets. Android and Desktop each manage local storage, transfers and offline playback. Desktop exposes those capabilities to its bundled Web interface through Electron. Orchestrator owns authorized server snapshots and delivery.

## Observing artist follow identity

When an artist has one uniquely mapped MusicBrainz identity in its library,
its item can include `artistFollowIdentity`, containing the observed
`musicBrainzId` and this account's `followingRevision`. Treat the two values
as one observation on that exact presented artist and account. Preserve them
with the presentation in offline caches. Do not infer either value from the
display name, credits, images, general provider metadata, or another fetch
made after the user acted. A missing observation is not an assertion that the
artist has no provider identity.

## Download maintenance

The `item-bundle-refresh` capability advertises `GET /api/offline/items/{item_id}/bundle`. It accepts the saved source ID and revision, authorizes current library access, and discovers current external text subtitles and lyrics independently of prepared-asset reservations. Subtitle descriptors use stable file identities and content/display revisions; delivery validates source membership and the requested revision. Prepared asset bundles retain their existing contract.

The item bundle is an external-subtitle snapshot, not a replacement manifest for embedded tracks. When the saved media source changes or disappears, clients retain saved timing-dependent attachments until media replacement. Presentation metadata can still refresh. Available source descriptors contain public media properties only, never filesystem locations.

Android maintains attachments in bounded background work. Full media replacement is explicit by default, optionally automatic at the same source and quality, and uses the normal selection/preparation/delivery routes. Release server support before clients consume the new capability.

## Change and verification route

When changing offline request/response contracts, refresh the curated OpenAPI snapshot and fixtures. Validate Orchestrator offline changes with:

```powershell
$env:PYTHONPATH = 'orchestrator'
python -m unittest discover -s orchestrator/test -p '*_test.py'
python orchestrator/scripts/export_openapi.py --check
python orchestrator/scripts/generate_contract_fixtures.py --check
```

For changes to shared endpoints, check the affected Android fixtures and offline tests and the [Desktop download tests](https://github.com/Loco-CTO/zenstream-desktop/blob/main/test/downloads.test.cjs).

### Repairing a reviewed historical artist follow

The separate artist catalog split does not guess which artist an old ambiguous
follow meant. For a follow that retained an explicit MusicBrainz artist ID, a
server operator may repair one reviewed association if the original local
artist now has a different explicit ID and the intended ID maps to exactly
one other artist in the same library. Local-only, missing, ambiguous, revoked,
already aligned, and conflicting follows are not changed.

Use the running version's local maintenance script, not direct SQL updates.
Stop the server, take a consistent database backup and make sure you know the
specific follow row to review. The script requires the existing database path;
it never creates a database or applies migrations. Preview is read-only. Ask
the account owner to verify which artist they intended to follow and the local
destination before applying. Treat the reviewed JSON as private account data.

```sh
python orchestrator/scripts/repair_artist_follow.py --database /path/to/orchestrator.db --preview FOLLOW_ID > review.json
python orchestrator/scripts/repair_artist_follow.py --database /path/to/orchestrator.db --apply-reviewed review.json
```

Apply rechecks the exact follow, MusicBrainz membership, library grant and
following revisions in one transaction. A stale plan does not write; preview
again after investigating the change. The repair preserves the follow's
creation date and advances the account-sync revisions of both artists. It
does not rescan content, send or replay notifications, or change other
follows. Restart the server after the repair. Do not restart on a server
version without the repair guard: it would accept stale offline operations.

On repaired artist/account pairs only, offline follow changes require the
MusicBrainz identity the client observed in its artist presentation
(`payload.observedArtistMusicBrainzId`) and a following revision from after
the repair. The server also verifies the supplied ID still maps uniquely to
the operation's local artist. This prevents a trusted clock or a newer
revision alone from applying an action from stale cached artist metadata.
Current Android versions that omit that identity get a terminal
`superseded` acknowledgement with canonical state, even if they are
connected. Use the Web app for follow changes to those specific artists
until the Android client sends the observed ID. Other following, favorites,
playback progress and downloads use their normal paths.
