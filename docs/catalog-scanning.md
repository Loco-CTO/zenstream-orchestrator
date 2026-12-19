# Catalog scanning and artwork variants

## Scan admission

Watcher-targeted scans classify and remove only the selected top-level roots. A movie root needs a supported video file. A TV root needs at least one mapped episode. Empty movie, series, and season directories are not persisted. When both paths are scanned together, a TV folder move keeps the existing series and season IDs only if the complete episode tree is matched uniquely, episode and season numbering is unchanged, and provider identities do not conflict.

If a candidate media path or traversal cannot be inspected, defer the whole affected root. Do not reject it or include it in missing-path or move cleanup. Watchdog events or the periodic full scan can retry later.

After move reconciliation, a populated library must match at least one previously indexed movie, episode, or track before pruning. This protects saved state during manual scans, Startup scans, and Music Catalog Repair even when the wrong mount contains playable files. A held scan discards new entries so retries cannot mistake them for previous matches. A watcher reconcile with no matches in its targets may still clean up individual removals if an indexed media file outside those targets is present. A new empty library can finish its initial scan. The dashboard shows a warning when a scan is stopped. Check the mount and rescan; if the entire library was intentionally retired, use the dashboard's explicit **Delete library** action instead. That action removes the library and its saved catalog state, not the files on disk.

A scan also stops when it discovers new playable items while an indexed top-level root has lost all matching playable media. A surviving item in another root does not authorize that replacement. A targeted admission checks original playable paths in other roots before accepting the new media. Existing movie folders retain their indexed sources when all playable paths change unless a stored fingerprint identifies a renamed source. The scanner derives this protection from the indexed paths and admissions, so it works with copied database backups without an explicit restore flag. Ordinary deletions with no simultaneous replacement still use the existing cleanup rules. Files at the same indexed path still use the existing in-place update rules. For an intentional replacement, verify the mount, reconcile the verified removal before adding new media, or explicitly remove a library that is being retired.

After restoring a database, verify a known media file is visible from inside the container at the original library path before scanning. The supplied Compose config refuses to create a missing `LIBRARY_PATH` directory, but a wrong directory that already exists can still mount.

Music artists with track credits can exist without artist directories. MusicBrainz artist IDs are identity, not display names: different IDs can have the same name and still own separate albums, artwork, and credits. A name-only credit is linked only when the local match is unambiguous. Folder and existing release ownership can keep an untagged rescan attached to the right artist without altering its identity. Scanning, sidecar processing, and missing-metadata recovery do not replace an existing or manually selected artist ID.

Missing-path cleanup retains participating artists; orphan cleanup removes artists whose final credit and release are gone unless they are followed. Credit repair uses retained exact evidence. It preserves existing conflicting same-name release owners and follows rather than guessing which historical identity was correct. If earlier versions already discarded identity evidence, this change does not reconstruct it. Client-facing album and track credits use local artist IDs for navigation.

## Reconcile and watcher behavior

Recognized leaf moves preserve the item ID and use the playable fingerprints independently of filename order. Source IDs and probe data follow matching files, not sorted file positions. Added artwork or text sidecars are adopted and removed sidecars do not displace the playable source. Ambiguous duplicate file matches do not reuse an old source ID without a unique filename match.

Target comparisons and root locks use platform-aware path normalization. A stale reconcile with no due targets completes without scanning or unscoped cleanup. Persist the first target immediately, batch repeated event counters and revisions, and flush before selection and shutdown.

A watcher move between two top-level roots links both roots in the durable queue. Changes to either root debounce the whole linked set (up to 30 seconds from its first linked move), without delaying unrelated roots. Chained moves remain linked, and a scan acknowledges the set only if no newer revision arrived.

Windows watcher registration is owned by `orchestrator/app/filesystem_watcher.py`. Its native `ReadDirectoryChangesW` mask excludes last-access notifications so scanner reads do not trigger another reconcile. Do not change the machine-wide Windows last-access policy or patch the installed Watchdog package.

### Content evidence for track moves

First admission of audio still avoids bulk file reads. Saving a favorite, playback
position, or play start can queue a best-effort background SHA-256 for a track
with exactly one indexed source of at most 16 MiB. The same applies to committed
offline account sync. The single worker admits at most 32 pending tracks; it
does not add file reads to the state request. It checks the scanned file
binding before saving evidence and ignores unstable files.

When reconciling a vanished track with recorded evidence, the scanner compares
same-size candidates in the affected library. It may read at most 16 candidate
files and 64 MiB in a reconcile, and it will not accept a partially checked
group. The existing track, source, and account state survive only a unique
full-file match. If evidence is stale, mismatched, ambiguous, or unavailable,
the scanner does not substitute the weaker stat fingerprint for a witnessed
track. An observed in-place file update invalidates the old evidence. Tracks
that have never been witnessed still use the existing scan behavior; this is
not a historical repair or a guarantee for large, unavailable, or recently
queued tracks.

## Local metadata and artwork

NFO sidecars are bounded `metadata` rows for supported movie, series, season, episode, artist, release, and track entities. Normalized local fields take precedence over provider values. Conventional artwork selection must remain consistent across scanning, projections, and image routes.

Artwork variants use the database-adjacent `artwork-variant-cache`, with source-versioned 160 px and 320 px WebP files. Prewarming is bounded background work. There is intentionally no byte-cap or LRU eviction; cleanup removes incomplete temporary files and variants for sources no longer selected. The administrator status endpoint is read-only and returns the in-memory snapshot without conversions or a recursive cache scan.

An unresolved conversion failure for a selected variant degrades prewarm status. A successful retry clears that failure. The conversion failure count remains cumulative for the lifetime of the backend process.

## Source and verification

Start with `orchestrator/app/catalog.py`, `filesystem_watcher.py`, `artwork_variants.py`, the targeted reconcile services, and their tests under `orchestrator/test/`. Keep behavior changes scoped to the affected root or cache lifecycle and cover deferral and cleanup boundaries.
