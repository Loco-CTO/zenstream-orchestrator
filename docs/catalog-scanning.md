# Catalog scanning and artwork variants

## Scan admission

Watcher-targeted scans classify and remove only the selected top-level roots. A movie root needs a supported video file. A TV root needs at least one mapped episode. Empty movie, series, and season directories are not persisted. When both paths are scanned together, a TV folder move keeps the existing series and season IDs only if the complete episode tree is matched uniquely, episode and season numbering is unchanged, and provider identities do not conflict.

If a candidate media path or traversal cannot be inspected, defer the whole affected root. Do not reject it or include it in missing-path or move cleanup. Watchdog events or the periodic full scan can retry later.

Music artists with track credits can exist without artist directories. Missing-path cleanup retains them, then music orphan cleanup removes artists whose final credit and release are gone. The versioned music catalog repair reconstructs credits from indexed metadata. The missing metadata job uses MusicBrainz artist IDs from credits and searches for a unique name match for folderless artists without an ID. Client-facing album and track credits use the local artist ID for navigation.

## Reconcile and watcher behavior

Recognized leaf moves preserve the item ID and use the playable fingerprints independently of filename order. Source IDs and probe data follow matching files, not sorted file positions. Added artwork or text sidecars are adopted and removed sidecars do not displace the playable source. Ambiguous duplicate file matches do not reuse an old source ID without a unique filename match.

Target comparisons and root locks use platform-aware path normalization. A stale reconcile with no due targets completes without scanning or unscoped cleanup. Persist the first target immediately, batch repeated event counters and revisions, and flush before selection and shutdown.

A watcher move between two top-level roots links both roots in the durable queue. Changes to either root debounce the whole linked set (up to 30 seconds from its first linked move), without delaying unrelated roots. Chained moves remain linked, and a scan acknowledges the set only if no newer revision arrived.

Windows watcher registration is owned by `orchestrator/app/filesystem_watcher.py`. Its native `ReadDirectoryChangesW` mask excludes last-access notifications so scanner reads do not trigger another reconcile. Do not change the machine-wide Windows last-access policy or patch the installed Watchdog package.

## Local metadata and artwork

NFO sidecars are bounded `metadata` rows for supported movie, series, season, episode, artist, release, and track entities. Normalized local fields take precedence over provider values. Conventional artwork selection must remain consistent across scanning, projections, and image routes.

Artwork variants use the database-adjacent `artwork-variant-cache`, with source-versioned 160 px and 320 px WebP files. Prewarming is bounded background work. There is intentionally no byte-cap or LRU eviction; cleanup removes incomplete temporary files and variants for sources no longer selected. The administrator status endpoint is read-only and returns the in-memory snapshot without conversions or a recursive cache scan.

An unresolved conversion failure for a selected variant degrades prewarm status. A successful retry clears that failure. The conversion failure count remains cumulative for the lifetime of the backend process.

## Source and verification

Start with `orchestrator/app/catalog.py`, `filesystem_watcher.py`, `artwork_variants.py`, the targeted reconcile services, and their tests under `orchestrator/test/`. Keep behavior changes scoped to the affected root or cache lifecycle and cover deferral and cleanup boundaries.
