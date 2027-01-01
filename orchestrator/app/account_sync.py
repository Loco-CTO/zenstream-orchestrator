import time
import uuid


def sync_available(db):
    rows = db.read_execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_sync_epochs'"
    )
    return isinstance(rows, (list, tuple)) and bool(rows)


def epochs(db, user_id):
    rows = db.read_execute(
        "SELECT history_epoch,privacy_epoch FROM account_sync_epochs WHERE user_id=?",
        (user_id,),
    )
    return {
        "historyEpoch": rows[0][0] if rows else 0,
        "privacyEpoch": rows[0][1] if rows else 0,
    }


def clear_history_barrier(db, user_id):
    if sync_available(db):
        db.execute(
            "INSERT INTO account_sync_epochs(user_id,history_epoch) VALUES(?,1) ON CONFLICT(user_id) DO UPDATE SET history_epoch=history_epoch+1,privacy_epoch=privacy_epoch+1",
            (user_id,),
        )


def field_revision(db, user_id, target_id, field):
    rows = db.read_execute(
        "SELECT revision,activity_ms,event_id FROM account_sync_fields WHERE user_id=? AND target_id=? AND field=?",
        (user_id, target_id, field),
    )
    return (
        {"revision": rows[0][0], "activityMs": rows[0][1], "eventId": rows[0][2]}
        if rows
        else {"revision": 0, "activityMs": 0, "eventId": ""}
    )


def apply_online_catalog_state(catalog, user_id, target_id, changes, *, progress=False):
    """Apply a direct client write and record its ordering against offline operations."""
    db = catalog.db
    with db.transaction() as cursor:
        entity = catalog.require_entity(user_id, target_id)
        result = (
            catalog.update_progress(user_id, target_id, changes)
            if progress
            else catalog.update_state(user_id, target_id, changes)
        )
        if (
            isinstance(changes, dict)
            and sync_available(db)
            and (not progress or catalog._watch_history_enabled(user_id))
        ):
            fields = set()
            if "favorite" in changes:
                fields.add("favorite")
            if changes.get("following") is not None:
                fields.add("following")
            if any(
                key in changes
                for key in ("played", "positionSeconds", "durationSeconds")
            ):
                fields.add("playback")
            playback_targets = {target_id}
            if isinstance(changes.get("played"), bool) and entity[3] in {
                "series",
                "season",
                "collection",
                "artist",
                "release",
            }:
                _, children, _ = catalog._relationship_graph_for_entity(
                    user_id, target_id
                )
                playback_targets.update(catalog._walk_children(target_id, children))
            now = time.time_ns() // 1_000_000
            event_id = str(uuid.uuid4())
            cursor.executemany(
                "INSERT INTO account_sync_fields(user_id,target_id,field,revision,activity_ms,event_id) "
                "VALUES(?,?,?,1,?,?) ON CONFLICT(user_id,target_id,field) DO UPDATE SET "
                "revision=revision+1,activity_ms=MAX(activity_ms+1,excluded.activity_ms),"
                "event_id=excluded.event_id",
                [
                    (user_id, target, field, now, event_id)
                    for field in fields
                    for target in (
                        playback_targets if field == "playback" else {target_id}
                    )
                ],
            )
    # Catalog writes defer track maintenance when called inside a transaction.
    if entity[3] == "track" and (
        result.get("favorite") or result.get("positionSeconds") or result.get("played")
    ):
        catalog._queue_track_move_witness(target_id)
    return result
