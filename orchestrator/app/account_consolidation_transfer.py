"""Writer transaction and restart recovery for a reviewed consolidation."""

import json

from app.account_transfer_offline import transfer_offline_selections
from app.models.account import _iso

# The primary keys listed here are account-local. Existing destination rows
# win these collisions. The reviewed source rows remain on the retired account
# in this case, so the transfer itself does not destructively resolve them.
_DESTINATION_WINS = {
    "user_library_access": ("library_id",),
    "notifications": ("dedupe_key",),
    "user_follow_targets": ("library_id", "target_type", "provider", "provider_id"),
    "account_preferences": ("user_id",),
}


def _history_allowed(cursor, participants):
    # Importing the other party's history after either account erased history
    # can resurrect a cleared entry. Preserve each account's privacy boundary.
    for user_id in participants:
        epoch = cursor.execute(
            "SELECT history_epoch,privacy_epoch FROM account_sync_epochs WHERE user_id=?",
            (user_id,),
        ).fetchone()
        preference = cursor.execute(
            "SELECT watch_history_enabled FROM account_preferences WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if (epoch and any(epoch)) or preference == (0,):
            return False
    return True


def describe_server_transfer(cursor, source, destination):
    """Describe the supported server policy in the exact document both approve."""
    participants = (source, destination)
    tables = (
        *_DESTINATION_WINS,
        "user_item_state",
        "user_play_events",
        "user_playlists",
        "offline_selections",
        "offline_asset_reservations",
        "user_avatars",
    )
    return {
        "sourceRecords": {
            table: cursor.execute(
                f"SELECT COUNT(*) FROM {table} WHERE user_id=?", (source,)
            ).fetchone()[0]
            for table in tables
        },
        "sourceOnlyLibraryIds": [
            library_id
            for (library_id,) in cursor.execute(
                "SELECT library_id FROM user_library_access WHERE user_id=? "
                "EXCEPT SELECT library_id FROM user_library_access WHERE user_id=? "
                "ORDER BY library_id",
                participants,
            )
        ],
        "collidingItemFields": {
            "favorite": cursor.execute(
                "SELECT COUNT(*) FROM user_item_state s JOIN user_item_state d "
                "ON d.user_id=? AND d.entity_id=s.entity_id "
                "WHERE s.user_id=? AND s.favorite<>d.favorite",
                (destination, source),
            ).fetchone()[0],
            "playback": cursor.execute(
                "SELECT COUNT(*) FROM user_item_state s JOIN user_item_state d "
                "ON d.user_id=? AND d.entity_id=s.entity_id WHERE s.user_id=? "
                "AND (s.played,s.play_count,s.position_seconds,s.duration_seconds,s.last_played_at) "
                "IS NOT (d.played,d.play_count,d.position_seconds,d.duration_seconds,d.last_played_at)",
                (destination, source),
            ).fetchone()[0],
        },
        "history": "transfer"
        if _history_allowed(cursor, participants)
        else "keep-separate",
        "sourceRole": "retired-member",
        "destinationRole": "root",
        "credentialsAndSubtitlePermissions": "keep-separate",
        "avatar": "keep-separate",
        "transferredPlaylists": "private",
        "reauthenticate": ["source", "destination"],
    }


def _move_nonconflicting(cursor, table, keys, source, destination):
    match = " AND ".join(f"d.{key}=s.{key}" for key in keys if key != "user_id")
    match_destination = f" AND {match}" if match else ""
    cursor.execute(
        f"UPDATE {table} AS s SET user_id=? WHERE s.user_id=? AND NOT EXISTS "
        f"(SELECT 1 FROM {table} AS d WHERE d.user_id=?{match_destination})",
        (destination, source, destination),
    )
    return cursor.rowcount


def _move_item_state(cursor, source, destination, move_history):
    history = (
        "s.played,s.play_count,s.position_seconds,s.duration_seconds,s.last_played_at"
        if move_history
        else "0,0,0,0,NULL"
    )
    # Insert through the existing sync triggers to allocate destination
    # revisions. Never copy an account's ledger or sequence into another account.
    cursor.execute(
        "INSERT INTO user_item_state(user_id,entity_id,favorite,played,play_count,"
        "position_seconds,duration_seconds,last_played_at,updated_at) "
        f"SELECT ?,s.entity_id,s.favorite,{history},s.updated_at "
        "FROM user_item_state s WHERE s.user_id=? AND (? OR s.favorite<>0) "
        "ON CONFLICT(user_id,entity_id) DO UPDATE SET "
        "favorite=MAX(user_item_state.favorite,excluded.favorite) "
        "WHERE excluded.favorite>user_item_state.favorite",
        (destination, source, move_history),
    )
    return cursor.rowcount


def _require_library_access(cursor, source, destination):
    inaccessible = cursor.execute(
        """
        WITH entities(id) AS (
            SELECT entity_id FROM user_item_state WHERE user_id=:source
            UNION SELECT entity_id FROM user_play_events WHERE user_id=:source
            UNION SELECT i.entity_id FROM user_playlist_items i
                JOIN user_playlists p ON p.id=i.playlist_id WHERE p.user_id=:source
            UNION SELECT root_id FROM offline_selections
                WHERE user_id=:source AND root_type<>'playlist'
            UNION SELECT i.entity_id FROM offline_selection_items i
                JOIN offline_selections s ON s.id=i.selection_id WHERE s.user_id=:source
            UNION SELECT m.entity_id FROM offline_selection_metadata m
                JOIN offline_selections s ON s.id=m.selection_id WHERE s.user_id=:source
            UNION SELECT f.entity_id FROM offline_selection_frontier f
                JOIN offline_selections s ON s.id=f.selection_id
                WHERE s.user_id=:source AND f.kind<>'playlist'
            UNION SELECT entity_id FROM notifications
                WHERE user_id=:source AND entity_id IS NOT NULL
            UNION SELECT series_id FROM notifications
                WHERE user_id=:source AND series_id IS NOT NULL
            UNION SELECT artist_id FROM notifications
                WHERE user_id=:source AND artist_id IS NOT NULL
        )
        SELECT 1 FROM entities e
        WHERE NOT EXISTS (
            SELECT 1 FROM library_entities l
            JOIN user_library_access a ON a.library_id=l.library_id
            WHERE l.id=e.id AND a.user_id IN (:source,:destination)
        )
        UNION ALL
        SELECT 1 FROM offline_selections s
        WHERE s.user_id=:source AND s.root_type='playlist'
        AND NOT EXISTS (
            SELECT 1 FROM user_playlists p WHERE p.id=s.root_id AND p.user_id=:source
        )
        UNION ALL
        SELECT 1 FROM user_follow_targets f WHERE f.user_id=:source
        AND NOT EXISTS (
            SELECT 1 FROM user_library_access a
            WHERE a.library_id=f.library_id AND a.user_id IN (:source,:destination)
        )
        LIMIT 1
        """,
        {"source": source, "destination": destination},
    ).fetchone()
    if inaccessible:
        raise ValueError("Review inaccessible media before transferring this account.")


def _move_playlists(cursor, source, destination):
    # Ownership alone does not run the name, description or membership
    # triggers. Initialize the destination ledger from the moved state.
    cursor.execute(
        """
        WITH fields(target_id, field) AS (
            SELECT p.id,f.column1 FROM user_playlists p
            CROSS JOIN (VALUES ('create'),('name'),('description'),('order')) f
            WHERE p.user_id=:source
            UNION ALL
            SELECT p.id,'member:' || i.entity_id FROM user_playlists p
            JOIN user_playlist_items i ON i.playlist_id=p.id WHERE p.user_id=:source
        )
        INSERT INTO account_sync_fields(user_id,target_id,field,revision,activity_ms,event_id)
        SELECT :destination,target_id,field,1,
            CAST((julianday('now')-2440587.5)*86400000 AS INTEGER),'server'
        FROM fields WHERE TRUE
        ON CONFLICT(user_id,target_id,field) DO UPDATE SET
            revision=revision+1,activity_ms=excluded.activity_ms,
            event_id=excluded.event_id,value_json=NULL
        """,
        {"source": source, "destination": destination},
    )
    cursor.execute(
        "UPDATE user_playlists SET user_id=?,is_private=1,share_token=NULL WHERE user_id=?",
        (destination, source),
    )
    return cursor.rowcount


class AccountConsolidationTransfer:
    def __init__(self, review):
        self.review = review
        self.account = review.account

    def commit(
        self,
        operation_id,
        review_id,
        participant,
        session_token,
        require_device_recovery=False,
    ):
        """Commit a live approved plan and save its receipt in the same write."""
        from app.account_consolidation_devices import persist_committed_native_plans

        with self.account.db.transaction() as cursor:
            plan = self.review.require_approvals(
                cursor, operation_id, review_id, participant, session_token
            )
            source = plan["sourceAccountId"]
            destination = plan["destinationAccountId"]
            expected = describe_server_transfer(cursor, source, destination)
            if plan["serverChanges"] != expected or plan["collisionChoices"].get(
                "server"
            ) != {
                "favorite": "preserve-either-favorite",
                "playback": "retain-destination",
                "other": "retain-destination",
            }:
                raise ValueError(
                    "Review the supported server transfer and collision choices."
                )
            _require_library_access(cursor, source, destination)

            selections = cursor.execute(
                "SELECT id,root_id,root_type,language,state,created_at,error_code "
                "FROM offline_selections WHERE user_id=? ORDER BY id",
                (source,),
            ).fetchall()
            summary = transfer_offline_selections(
                cursor, source, destination, selections
            )
            for table, keys in _DESTINATION_WINS.items():
                summary[table] = _move_nonconflicting(
                    cursor, table, keys, source, destination
                )
            move_history = expected["history"] == "transfer"
            summary["user_item_state"] = _move_item_state(
                cursor, source, destination, move_history
            )
            summary["user_play_events"] = (
                _move_nonconflicting(
                    cursor,
                    "user_play_events",
                    ("playback_instance_id",),
                    source,
                    destination,
                )
                if move_history
                else 0
            )
            summary["user_playlists"] = _move_playlists(cursor, source, destination)

            # Promote first so the final-root trigger also protects this transition.
            cursor.execute("UPDATE users SET role='root' WHERE id=?", (destination,))
            cursor.execute(
                "UPDATE users SET role='member',disabled=1 WHERE id=?", (source,)
            )
            self.account.revoke_user(source)
            self.account.revoke_user(destination)

            now = _iso()
            cursor.execute(
                "INSERT INTO account_consolidation_receipts"
                "(preparation_id,review_id,source_id,destination_id,server_id,committed_at,summary) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    operation_id,
                    review_id,
                    source,
                    destination,
                    plan["serverInstanceId"],
                    now,
                    json.dumps(summary, sort_keys=True),
                ),
            )
            persisted = persist_committed_native_plans(
                cursor, operation_id, review_id, plan
            )
            if require_device_recovery and (
                not persisted or persisted != len(plan["deviceChanges"])
            ):
                raise ValueError(
                    "A recoverable native stage is required for every device."
                )
        return self._receipt(
            operation_id, plan["serverInstanceId"], destination, now, summary
        )

    @classmethod
    def recover(cls, account, operation_id, participant, session_token):
        """Return a committed receipt only to the live surviving account."""
        with account.db.transaction() as cursor:
            account._require_consolidation_session(cursor, participant, session_token)
            row = cursor.execute(
                "SELECT r.server_id,r.committed_at,r.summary FROM account_consolidation_receipts r "
                "JOIN offline_server o ON o.id=1 AND o.instance_id=r.server_id "
                "WHERE r.preparation_id=? AND r.destination_id=?",
                (operation_id, participant),
            ).fetchone()
            if row is None:
                raise KeyError("Transfer receipt not found.")
            return cls._receipt(
                operation_id, row[0], participant, row[1], json.loads(row[2])
            )

    @staticmethod
    def _receipt(operation_id, server_id, destination_id, committed_at, summary):
        return {
            "version": 1,
            "operationId": operation_id,
            "serverInstanceId": server_id,
            "destinationAccountId": destination_id,
            "state": "committed",
            "committedAt": committed_at,
            "transferred": summary,
        }
