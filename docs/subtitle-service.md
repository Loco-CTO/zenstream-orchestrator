# Subtitle service availability

The subtitle status endpoint reports `available: true` only when the selected
source has a matching media record and a recently successful authenticated
connection check. The Bazarr root uses the library path override when supplied
and otherwise uses the library's stored directory, as mapping sync does.
Older servers may omit `available`;
clients must treat an absent value as unavailable.

The background check also re-reads the specific movie or episode and its
assigned language profile, and checks health issues for the affected root and
profile. Unrelated service warnings do not disable a source. Checks are cached
briefly and the number of concurrent source checks is bounded.
Unknown or malformed health issues are treated as unavailable until they can
be identified; a newer Bazarr version may therefore require compatibility work.

The first check runs in the background. A client may see `unavailable` while the
check is pending or after it fails. Subsequent status requests schedule retries;
clients displaying a detail page or subtitle dialog should refresh the status
while visible and online. A recent successful result is retained while a
refresh is in progress, so availability is not an atomic guarantee that the
external service will remain reachable. Search and download must still handle
an upstream failure.

Removing the configuration uses the existing Admin action and clears its
mappings. Saving or removing configuration invalidates the cached check.
Availability responses never include the service credentials or health payload.

The Sync Bazarr mappings task reports a failed run when Bazarr inventory or
episode requests leave any series or movies deferred. Its summary retains the
mapping counts and the server log records the request failure. Check the Bazarr
connection and retry the task after correcting the problem. Existing mappings
for deferred records are preserved. A completed run can still have unmatched
episodes when no exact media match exists.

The upload form reads `GET /api/catalog/items/{entity_id}/bazarr/upload/options`
with the selected `sourceId`. It requires upload permission and resolves the
exact mapped movie or episode to its current Bazarr language profile. It returns
the language, Forced and hearing-impaired combinations the profile permits.
The client displays localized language names. This read does not reserve a
write. Upload still checks permission, mapping, profile and replacement
confirmation before writing because settings can change after the form loads.
