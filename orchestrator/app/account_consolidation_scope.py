import hashlib

# Session/token rows and derived projections are excluded. Routine sign-in and
# session touches must not invalidate a review of persistent account data.
_ACCOUNT_RECORDS = {
    "account_preferences": "user_id",
    "account_sync_fields": "user_id,target_id,field",
    "notifications": "id",
    "offline_asset_reservations": "asset_id,selection_id",
    "offline_selections": "id",
    "user_avatars": "user_id",
    "user_follow_targets": "id",
    "user_item_state": "user_id,entity_id",
    "user_library_access": "user_id,library_id",
    "user_play_events": "user_id,playback_instance_id",
    "user_playlists": "id",
    "user_subtitle_permissions": "user_id",
}


def server_scope_digest(cursor, source_id: str, destination_id: str) -> str:
    """Fingerprint current server records in the caller's account transaction.

    Keep the fingerprint and all underlying values server-side. Native queues
    and profile files are separate from this snapshot and need their own review.
    """
    participants = (source_id, destination_id)
    digest = hashlib.sha256(b"zenstream-account-server-scope-v1\n")

    def add_rows(label: str, query: str) -> None:
        digest.update(f"[{label}]\n".encode())
        for row in cursor.execute(query, participants):
            digest.update(repr(tuple(row)).encode("utf-8"))
            digest.update(b"\n")

    add_rows(
        "accounts",
        "SELECT id,username,role,disabled,password,password_scheme "
        "FROM users WHERE id IN (?,?) ORDER BY id",
    )
    add_rows(
        "device-identities",
        "SELECT id,user_id,device_key FROM user_devices "
        "WHERE user_id IN (?,?) ORDER BY id",
    )
    for table, keys in _ACCOUNT_RECORDS.items():
        add_rows(table, f"SELECT * FROM {table} WHERE user_id IN (?,?) ORDER BY {keys}")

    add_rows(
        "playlist-items",
        "SELECT i.* FROM user_playlist_items i JOIN user_playlists p ON p.id=i.playlist_id "
        "WHERE p.user_id IN (?,?) ORDER BY i.id",
    )
    for table, ordered in (
        ("offline_selection_frontier", "s.id,c.entity_id"),
        ("offline_selection_items", "s.id,c.entity_id"),
        ("offline_selection_metadata", "s.id,c.entity_id"),
    ):
        add_rows(
            table,
            f"SELECT c.* FROM {table} c JOIN offline_selections s ON s.id=c.selection_id "
            f"WHERE s.user_id IN (?,?) ORDER BY {ordered}",
        )
    return digest.hexdigest()


def require_current_preparation(cursor, operation_id, participant_id, now):
    """Validate the live participants, privacy/sync snapshots and server scope."""
    row = cursor.execute(
        "SELECT p.source_id,p.destination_id,p.server_id,p.server_scope_digest "
        "FROM account_consolidation_preparations p "
        "JOIN offline_server o ON o.id=1 AND o.instance_id=p.server_id "
        "JOIN users s ON s.id=p.source_id AND s.role='root' AND s.disabled=0 "
        "JOIN users d ON d.id=p.destination_id AND d.role='member' AND d.disabled=0 "
        "JOIN legacy_admin_identities l ON l.user_id=s.id "
        "WHERE p.id=? AND (p.source_id=? OR p.destination_id=?) "
        "AND p.cancelled_at IS NULL AND p.expires_at>?",
        (operation_id, participant_id, participant_id, now),
    ).fetchone()
    if not row:
        raise KeyError("Preparation not found.")

    source_id, destination_id, server_id, reviewed_scope = row
    for participant in (source_id, destination_id):
        snapshot = cursor.execute(
            "SELECT history_epoch,privacy_epoch FROM account_consolidation_epoch_snapshots WHERE preparation_id=? AND participant_id=?",
            (operation_id, participant),
        ).fetchone()
        current = cursor.execute(
            "SELECT history_epoch,privacy_epoch FROM account_sync_epochs WHERE user_id=?",
            (participant,),
        ).fetchone() or (0, 0)
        if snapshot is None or snapshot != current:
            raise ValueError("Account privacy state changed; start a new preparation.")
        sync_snapshot = cursor.execute(
            "SELECT device_id,sequence FROM account_consolidation_sync_snapshots "
            "WHERE preparation_id=? AND participant_id=? ORDER BY device_id",
            (operation_id, participant),
        ).fetchall()
        sync_current = cursor.execute(
            "SELECT device_id,sequence FROM account_sync_devices WHERE user_id=? ORDER BY device_id",
            (participant,),
        ).fetchall()
        if sync_snapshot != sync_current:
            raise ValueError(
                "Account synchronization state changed; start a new preparation."
            )
    if reviewed_scope != server_scope_digest(cursor, source_id, destination_id):
        raise ValueError("Account transfer scope changed; start a new preparation.")
    return source_id, destination_id, server_id
