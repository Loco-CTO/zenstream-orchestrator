# Catalog scanning and artwork variants

## Scan admission

Watcher-targeted scans classify and remove only the selected top-level roots. A movie root needs a supported video file. A TV root needs at least one mapped episode. Empty movie, series, and season directories are not persisted.

If a candidate media path or traversal cannot be inspected, defer the whole affected root. Do not reject it or include it in missing-path or move cleanup. Watchdog events or the periodic full scan can retry later.

Music artists with track credits can exist without artist directories. MusicBrainz artist IDs are identity, not display names: different IDs can have the same name and still own separate albums, artwork, and credits. A name-only credit is linked only when the local match is unambiguous. Folder and existing release ownership can keep an untagged rescan attached to the right artist without altering its identity. Scanning, sidecar processing, and missing-metadata recovery do not replace an existing or manually selected artist ID.

Missing-path cleanup retains participating artists; orphan cleanup removes artists whose final credit and release are gone unless they are followed. Credit repair uses retained exact evidence. It preserves existing conflicting same-name release owners and follows rather than guessing which historical identity was correct. If earlier versions already discarded identity evidence, this change does not reconstruct it. Client-facing album and track credits use local artist IDs for navigation.

## Reconcile and watcher behavior

Target comparisons and root locks use platform-aware path normalization. A stale reconcile with no due targets completes without scanning or unscoped cleanup. Persist the first target immediately, batch repeated event counters and revisions, and flush before selection and shutdown.

Windows watcher registration is owned by `orchestrator/app/filesystem_watcher.py`. Its native `ReadDirectoryChangesW` mask excludes last-access notifications so scanner reads do not trigger another reconcile. Do not change the machine-wide Windows last-access policy or patch the installed Watchdog package.

## Local metadata and artwork

NFO sidecars are bounded `metadata` rows for supported movie, series, season, episode, artist, release, and track entities. Normalized local fields take precedence over provider values. Conventional artwork selection must remain consistent across scanning, projections, and image routes.

Artwork variants use the database-adjacent `artwork-variant-cache`, with source-versioned 160 px and 320 px WebP files. Prewarming is bounded background work. There is intentionally no byte-cap or LRU eviction; cleanup removes incomplete temporary files and variants for sources no longer selected. The administrator status endpoint is read-only and returns the in-memory snapshot without conversions or a recursive cache scan.

An unresolved conversion failure for a selected variant degrades prewarm status. A successful retry clears that failure. The conversion failure count remains cumulative for the lifetime of the backend process.

## Source and verification

Start with `orchestrator/app/catalog.py`, `filesystem_watcher.py`, `artwork_variants.py`, the targeted reconcile services, and their tests under `orchestrator/test/`. Keep behavior changes scoped to the affected root or cache lifecycle and cover deferral and cleanup boundaries.
