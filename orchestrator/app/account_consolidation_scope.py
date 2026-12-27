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
