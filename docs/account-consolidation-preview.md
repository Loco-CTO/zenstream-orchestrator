# Account consolidation preview

The version 1 consolidation preview is a read-only inventory for an imported
root administrator and a separate member account. It requires a root browser
session and both account passwords, and rechecks account state and credentials
and the active browser session in the transaction that reads the inventory.
Responses are not cached.

The returned counts cover selected server records only. They do not cover all
ownership, do not determine how overlapping records should be combined, and
do not represent device-local profiles, files, pending operations or active
playback. `serverRecordsComplete` and `transferAvailable` are always false;
`deviceLocalData` is always `unknown`. A preview does not issue a transfer
token and cannot authorize a later transfer.

The preview identifies library IDs granted to the source but not the
destination, both current roles, and whether both accounts have preferences
or avatars. These are conflict-review inputs, not transfer decisions or a
promise that the destination will receive access.

The separate version 1 preparation endpoint can record an expiring, cancellable
intent after both passwords are verified. A caller-provided UUID makes retries
idempotent for the same accounts. It records the current server instance ID and
does not include credentials. It always reports `transferAvailable: false` and
`clientAction: none`; a preparation is not a client grant or authorization to
move data. Cancelling it requires the acting root's current password. Records
expire after one hour, and an expired request ID cannot start a new preparation.
Restoring or changing the server identity prevents replay of the old request.
Preparing, cancelling or expiring a record does not revoke sessions or alter
account data. Downgrading migration 0081 removes these inert records only.
The reported server instance ID is application data delivered over the existing
authenticated connection; it does not establish host identity before login.

The authenticated participant discovery endpoint returns at most 25 recent
preparations involving that account and the current server instance, including
their cancelled or expired state. It returns no preview counts or request IDs.
The source must still be an enabled imported root and the destination an enabled
member. The endpoint is informational: its response cannot grant a transfer or
request a client-side move.

A participant can record a version 1 observation for an active preparation
using a current session associated with a non-generic device record. Repeating
the observation from the same account and device is idempotent. The response
does not expose either participant's device ID. Session-to-device association
is application metadata, not proof of physical device possession. Observation
is not consent, not a transfer grant, and not evidence that every device has
observed the preparation. Cancelled, expired, stale-server and inaccessible
preparations cannot receive new observations. Browser cookie writes enforce
same-origin checks.

Preparation records the current history and privacy epochs of both accounts.
Observation fails if either epoch changes or a snapshot is missing. This guard
does not freeze account activity, reconcile pending operations, revoke earlier
observations, or establish that all account data is unchanged; a future
transfer must recheck its own barriers transactionally.

The server also snapshots both accounts' currently recorded sync-device
sequences in the preparation transaction. Observation rejects an added,
removed, or changed server sequence. These snapshots do not contain or inspect
device-local outboxes and do not prove that a device has no unsent operations.
They do not quiesce writes, authorize migration, or resolve sequence conflicts.

Media consolidation remains unsupported. Both accounts retain their existing
identities, media state, device associations and offline profiles. A future
transfer requires a separately reviewed server and client protocol with
recoverable ownership, conflict and privacy reconciliation.
