"""Unexposed building block for a future coordinated account transfer.

This is not an authorization or an account migration. A caller must establish
both-account consent, live library grants, privacy barriers, durable operation
idempotency, session handling, and device-local reconciliation before invoking
it as part of the same transaction as all other server ownership changes.
"""


class OfflineTransferConflict(ValueError):
    """The reviewed offline state is no longer safe to transfer."""


def transfer_offline_selections(cursor, source_id, destination_id, expected_rows):
    """Move source selections and their reservations inside an existing transaction.

    IDs and selection children remain unchanged. Source selection rows must match
    the reviewed snapshot, and all reservations touching either account must
    agree with their selection owner. The caller must separately review and
    revalidate child and reservation state and account access. A stale retry is
    rejected; caller-owned durable operation records must implement idempotency.
    """
    if not cursor.connection.in_transaction:
        raise RuntimeError("An existing transaction is required.")
    if (
        not isinstance(source_id, str)
        or not source_id
        or not isinstance(destination_id, str)
        or not destination_id
        or source_id == destination_id
        or not isinstance(expected_rows, (list, tuple))
        or any(
            not isinstance(row, (list, tuple))
            or len(row) != 7
            or not isinstance(row[0], str)
            or not row[0]
            for row in expected_rows
        )
    ):
        raise ValueError("Invalid account transfer input.")
    users = cursor.execute(
        "SELECT id FROM users WHERE id IN (?,?) AND COALESCE(disabled,0)=0",
        (source_id, destination_id),
    ).fetchall()
    if len(users) != 2:
        raise OfflineTransferConflict("Both accounts must remain available.")
    actual = cursor.execute(
        "SELECT id,root_id,root_type,language,state,created_at,error_code "
        "FROM offline_selections WHERE user_id=? ORDER BY id",
        (source_id,),
    ).fetchall()
    expected = sorted((tuple(row) for row in expected_rows), key=lambda row: row[0])
    if actual != expected:
        raise OfflineTransferConflict("Offline selection state changed after review.")
    inconsistent = cursor.execute(
        "SELECT 1 FROM offline_asset_reservations r "
        "LEFT JOIN offline_selections s ON s.id=r.selection_id "
        "WHERE (r.user_id IN (?,?) OR s.user_id IN (?,?)) "
        "AND (s.id IS NULL OR r.user_id<>s.user_id) LIMIT 1",
        (source_id, destination_id, source_id, destination_id),
    ).fetchone()
    if inconsistent:
        raise OfflineTransferConflict("Offline reservation ownership is inconsistent.")
    reservation_count = cursor.execute(
        "SELECT COUNT(*) FROM offline_asset_reservations WHERE user_id=?", (source_id,)
    ).fetchone()[0]
    cursor.execute(
        "UPDATE offline_selections SET user_id=? WHERE user_id=?",
        (destination_id, source_id),
    )
    if cursor.rowcount != len(actual):
        raise OfflineTransferConflict("Offline selections changed during transfer.")
    cursor.execute(
        "UPDATE offline_asset_reservations SET user_id=? WHERE user_id=?",
        (destination_id, source_id),
    )
    if cursor.rowcount != reservation_count:
        raise OfflineTransferConflict("Offline reservations changed during transfer.")
    return {"selections": len(actual), "reservations": reservation_count}
