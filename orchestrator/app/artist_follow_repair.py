"""Opt-in repair of a single reviewed historical MusicBrainz artist follow."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.account_sync import field_revision

# An internal marker in the existing field table, not an account-sync field
# sent in snapshots or otherwise written by clients.
REPAIR_BARRIER_FIELD = "artist-follow-repair-barrier"


class FollowRepairConflict(ValueError):
    """The exact reviewed follow can't safely be repaired."""


@dataclass(frozen=True)
class ArtistFollowRepair:
    follow_id: str
    server_instance_id: str
    user_id: str
    library_id: str
    musicbrainz_id: str
    source_artist_id: str
    source_musicbrainz_id: str
    destination_artist_id: str
    created_at: str
    updated_at: str
    source_revision: int
    destination_revision: int


def _canonical_mbid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _provider_id(executor, library_id: str, artist_id: str) -> str | None:
    rows = executor.execute(
        "SELECT p.provider_id FROM library_entities e "
        "JOIN entity_provider_ids p ON p.entity_id=e.id "
        "WHERE e.id=? AND e.library_id=? AND e.entity_type='artist' "
        "AND p.provider='musicbrainz' AND p.identifier_type='artist'",
        (artist_id, library_id),
    ).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _artist_ids(executor, library_id: str, mbid: str) -> list[str]:
    rows = executor.execute(
        "SELECT e.id FROM library_entities e "
        "JOIN entity_provider_ids p ON p.entity_id=e.id "
        "WHERE e.library_id=? AND e.entity_type='artist' AND p.provider='musicbrainz' "
        "AND p.identifier_type='artist' AND p.provider_id=? LIMIT 2",
        (library_id, mbid),
    ).fetchall()
    return [row[0] for row in rows]


def _current_revision(cursor, user_id: str, target_id: str) -> int:
    row = cursor.execute(
        "SELECT revision FROM account_sync_fields WHERE user_id=? "
        "AND target_id=? AND field='following'",
        (user_id, target_id),
    ).fetchone()
    return row[0] if row else 0


def preview_artist_follow_repair(cursor, follow_id: str) -> ArtistFollowRepair:
    """Read one exact candidate inside the caller's read or write transaction."""
    row = cursor.execute(
        "SELECT f.user_id,f.library_id,f.provider_id,f.entity_id,f.created_at,f.updated_at "
        "FROM user_follow_targets f "
        "JOIN user_library_access a ON a.user_id=f.user_id AND a.library_id=f.library_id "
        "JOIN libraries l ON l.id=f.library_id AND l.type='music' "
        "WHERE f.id=? AND f.target_type='artist' AND f.provider='musicbrainz'",
        (follow_id,),
    ).fetchone()
    if not row or not row[3] or not _canonical_mbid(row[2]):
        raise FollowRepairConflict(
            "No entitled explicit MusicBrainz follow for that row."
        )
    user, library, mbid, source, created, updated = row
    instance = cursor.execute(
        "SELECT instance_id FROM offline_server WHERE id=1"
    ).fetchone()
    if not instance or not instance[0]:
        raise FollowRepairConflict("The account-sync server identity is unavailable.")
    source_mbid = _provider_id(cursor, library, source)
    if not _canonical_mbid(source_mbid) or source_mbid == mbid:
        raise FollowRepairConflict(
            "The source has no distinct, explicit MusicBrainz identity."
        )
    destinations = _artist_ids(cursor, library, mbid)
    if len(destinations) != 1:
        raise FollowRepairConflict(
            "There is no unique artist with that MusicBrainz ID."
        )
    destination = destinations[0]
    if _artist_ids(cursor, library, source_mbid) != [source]:
        raise FollowRepairConflict("The source MusicBrainz identity is ambiguous.")
    if cursor.execute(
        "SELECT 1 FROM user_follow_targets WHERE user_id=? AND library_id=? "
        "AND target_type='artist' AND id<>? AND (entity_id IN (?,?) "
        "OR (provider='musicbrainz' AND provider_id=?) "
        "OR (provider='entity' AND provider_id IN (?,?)))",
        (
            user,
            library,
            follow_id,
            source,
            destination,
            source_mbid,
            source,
            destination,
        ),
    ).fetchone():
        raise FollowRepairConflict(
            "Another follow already refers to one of these artists."
        )
    return ArtistFollowRepair(
        follow_id,
        instance[0],
        user,
        library,
        mbid,
        source,
        source_mbid,
        destination,
        created,
        updated,
        _current_revision(cursor, user, source),
        _current_revision(cursor, user, destination),
    )


def apply_artist_follow_repair(cursor, reviewed: ArtistFollowRepair) -> None:
    """Repair only the reviewed row; caller must hold a serialized write transaction."""
    if preview_artist_follow_repair(cursor, reviewed.follow_id) != reviewed:
        raise FollowRepairConflict("The reviewed follow changed; preview it again.")
    now = datetime.now(UTC)
    user = reviewed.user_id
    source = reviewed.source_artist_id
    destination = reviewed.destination_artist_id
    updated = cursor.execute(
        "UPDATE user_follow_targets SET entity_id=?,updated_at=? WHERE id=? AND entity_id=? "
        "AND provider_id=? AND created_at=? AND updated_at=?",
        (
            destination,
            now.isoformat(),
            reviewed.follow_id,
            source,
            reviewed.musicbrainz_id,
            reviewed.created_at,
            reviewed.updated_at,
        ),
    ).rowcount
    if updated != 1:
        raise FollowRepairConflict("The reviewed follow changed; preview it again.")
    activity = int(now.timestamp() * 1000)
    for target, previous in (
        (source, reviewed.source_revision),
        (destination, reviewed.destination_revision),
    ):
        # Current migrations stamp the destination automatically, but not the
        # former association. Stamp any unadvanced revision explicitly.
        if _current_revision(cursor, user, target) <= previous:
            cursor.execute(
                "INSERT INTO account_sync_fields(user_id,target_id,field,revision,activity_ms,event_id) "
                "VALUES(?,?,'following',1,?,'server') "
                "ON CONFLICT(user_id,target_id,field) DO UPDATE SET "
                "revision=revision+1,activity_ms=MAX(activity_ms,excluded.activity_ms),event_id='server'",
                (user, target, activity),
            )
        cursor.execute(
            "INSERT INTO account_sync_fields(user_id,target_id,field,revision,activity_ms,event_id) "
            "VALUES(?,?,?,?,?,'server') ON CONFLICT(user_id,target_id,field) DO UPDATE SET "
            "revision=MAX(revision,excluded.revision),activity_ms=excluded.activity_ms,event_id='server'",
            (
                user,
                target,
                REPAIR_BARRIER_FIELD,
                _current_revision(cursor, user, target),
                activity,
            ),
        )


def permits_repaired_artist_follow(db, user_id, entity, operation) -> bool:
    """Reject offline input that cannot prove it observed this artist after repair."""
    barrier = field_revision(db, user_id, entity[0], REPAIR_BARRIER_FIELD)["revision"]
    if not barrier:
        return True
    observed = operation.payload.get("observedArtistMusicBrainzId")
    if operation.baseRevision < barrier or not _canonical_mbid(observed):
        return False
    rows = db.read_execute(
        "SELECT e.id FROM library_entities e "
        "JOIN entity_provider_ids p ON p.entity_id=e.id "
        "WHERE e.library_id=? AND e.entity_type='artist' AND p.provider='musicbrainz' "
        "AND p.identifier_type='artist' AND p.provider_id=? LIMIT 2",
        (entity[1], observed),
    )
    return rows == [(entity[0],)]
