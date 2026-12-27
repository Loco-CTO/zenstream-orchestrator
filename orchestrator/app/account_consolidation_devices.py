"""Verified device stages and the writer-side account consolidation resolver."""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal
from uuid import UUID

from app.account_consolidation_review import ReviewedPlan
from app.account_consolidation_scope import require_current_preparation
from app.account_consolidation_transfer import describe_server_transfer
from app.models.account import _iso, _now
from app.models.playback_viewer import NATIVE_CLIENT_NAMES
from pydantic import BaseModel, Field

_WEB_DEVICE_KEYS = {"browser-ephemeral", "browser-server"}
_LEGACY_DEVICE_KEYS = _WEB_DEVICE_KEYS | {"legacy"}
_COLLISION_CHOICES = {"keep-source", "keep-destination"}
_DESKTOP_CLIENT = "ZenStream Desktop"


class DesktopSyncBindingRequest(BaseModel):
    serverInstanceId: str = Field(min_length=1, max_length=200)
    syncDeviceId: str = Field(min_length=1, max_length=200)
    sequence: int = Field(strict=True, ge=1, le=9223372036854775807)
    operationId: UUID
    continuityProof: str = Field(pattern=r"^[a-f0-9]{64}$", examples=["0" * 64])


class DesktopSyncBindingResponse(BaseModel):
    version: Literal[1] = 1
    serverInstanceId: str
    syncDeviceId: str
    bound: Literal[True]


@dataclass(frozen=True)
class VerifiedNativeStage:
    """A durable local write barrier, verified by the trusted native adapter.

    There is no public adapter yet. A requester's assertion of an empty
    outbox, or a preparation observation, cannot construct this evidence.
    """

    operation_id: str
    server_id: str
    device_key: str
    sync_id: str
    sequence: int
    receipt_id: str | None
    stage_id: UUID
    inventory_digest: str
    collisions: tuple[tuple[str, str], ...]

    def document(self):
        if not isinstance(self.stage_id, UUID) or not re.fullmatch(
            r"[a-f0-9]{64}", self.inventory_digest
        ):
            raise ValueError(
                "A durable native stage and inventory digest are required."
            )
        decisions = dict(self.collisions)
        if len(decisions) != len(self.collisions) or any(
            not key or len(key) > 200 or choice not in _COLLISION_CHOICES
            for key, choice in decisions.items()
        ):
            raise ValueError("Each native collision must have one explicit choice.")
        return json.dumps(
            {
                "stageId": str(self.stage_id),
                "inventoryDigest": self.inventory_digest,
                "collisions": decisions,
            },
            separators=(",", ":"),
            sort_keys=True,
        )


def _registered_session(cursor, participant, session, now):
    device = cursor.execute(
        "SELECT d.id,d.device_key,d.client_name FROM user_sessions s "
        "JOIN user_devices d ON d.id=s.device_id AND d.user_id=s.user_id "
        "WHERE s.user_id=? AND s.id=? AND s.revoked_at IS NULL "
        "AND s.access_expires_at>? AND s.expires_at>?",
        (participant, session, now, now),
    ).fetchone()
    if (
        device
        and device[1]
        and device[1].lower() not in _LEGACY_DEVICE_KEYS
        and device[2] in NATIVE_CLIENT_NAMES
    ):
        return device
    return None


def _acknowledged_cursor(cursor, participant, device_key):
    row = cursor.execute(
        "SELECT sequence FROM account_sync_devices WHERE user_id=? AND device_id=?",
        (participant, device_key),
    ).fetchone()
    if not row:
        return (0, None)
    receipt = cursor.execute(
        "SELECT operation_id FROM account_sync_receipts WHERE user_id=? "
        "AND device_id=? AND sequence=? AND digest_version=1",
        (participant, device_key, row[0]),
    ).fetchone()
    return (row[0], receipt[0]) if receipt else None


def _bound_sync_id(cursor, participant, device_id, device_key, server_id):
    binding = cursor.execute(
        "SELECT sync_id FROM account_consolidation_desktop_bindings "
        "WHERE participant_id=? AND device_id=? AND server_id=?",
        (participant, device_id, server_id),
    ).fetchone()
    return binding[0] if binding else device_key


def bind_desktop_sync(
    account, participant, token, server_id, sync_id, sequence, operation_id, proof
):
    """Prove continuity of a historical Desktop cursor without advancing it."""
    now = _iso()
    with account.db.transaction() as cursor:
        session = account._require_consolidation_session(cursor, participant, token)
        device = _registered_session(cursor, participant, session, now)
        if not device or device[2] != _DESKTOP_CLIENT:
            raise PermissionError("A current registered Desktop device is required.")
        if cursor.execute(
            "SELECT instance_id FROM offline_server WHERE id=1"
        ).fetchone() != (server_id,):
            raise ValueError("Server identity changed.")
        # A historical cursor cannot take the identity of a registered device.
        # A directly registered cursor requires no historical binding.
        if cursor.execute(
            "SELECT 1 FROM user_devices WHERE user_id=? AND device_key=?",
            (participant, sync_id),
        ).fetchone():
            raise ValueError("This sync identity is already registered.")
        receipt = cursor.execute(
            "SELECT r.content_digest FROM account_sync_devices d "
            "JOIN account_sync_receipts r ON r.user_id=d.user_id "
            "AND r.device_id=d.device_id AND r.sequence=d.sequence "
            "WHERE d.user_id=? AND d.device_id=? AND d.sequence=? "
            "AND r.operation_id=? AND r.digest_version=1",
            (participant, sync_id, sequence, operation_id),
        ).fetchone()
        if not receipt or not hmac.compare_digest(receipt[0], proof):
            raise ValueError(
                "The supplied proof does not match the latest acknowledgement."
            )
        matches = cursor.execute(
            "SELECT device_id,sync_id,server_id FROM account_consolidation_desktop_bindings "
            "WHERE participant_id=? AND (device_id=? OR sync_id=?)",
            (participant, device[0], sync_id),
        ).fetchall()
        binding = (device[0], sync_id, server_id)
        if matches and matches != [binding]:
            raise ValueError(
                "This Desktop device or sync identity already has a binding."
            )
        if not matches:
            if cursor.execute(
                "SELECT 1 FROM account_sync_devices WHERE user_id=? AND device_id=?",
                (participant, device[1]),
            ).fetchone():
                raise ValueError(
                    "The Desktop installation already has a separate cursor."
                )
            cursor.execute(
                "INSERT INTO account_consolidation_desktop_bindings "
                "(participant_id,device_id,sync_id,server_id) VALUES(?,?,?,?)",
                (participant, *binding),
            )
        return {
            "version": 1,
            "serverInstanceId": server_id,
            "syncDeviceId": sync_id,
            "bound": True,
        }


def record_verified_native_stage(
    account, participant, token, evidence: VerifiedNativeStage
):
    """Accept verified adapter evidence under a current, directly bound session."""
    if not isinstance(evidence, VerifiedNativeStage):
        raise TypeError("Trusted native stage evidence is required.")
    document = evidence.document()
    now = _now()
    with account.db.transaction() as cursor:
        session = account._require_consolidation_session(cursor, participant, token)
        _, _, server = require_current_preparation(
            cursor, evidence.operation_id, participant, _iso(now)
        )
        device = _registered_session(cursor, participant, session, _iso(now))
        if not device:
            raise PermissionError("A current registered native device is required.")
        if evidence.server_id != server or device[1] != evidence.device_key:
            raise ValueError(
                "The verified stage belongs to a different server or device."
            )
        sync_id = _bound_sync_id(cursor, participant, device[0], device[1], server)
        if evidence.sync_id != sync_id:
            raise ValueError("This synchronization ID has no verified device binding.")
        if _acknowledged_cursor(cursor, participant, sync_id) != (
            evidence.sequence,
            evidence.receipt_id,
        ):
            raise ValueError("The local drain does not match the acknowledged cursor.")
        cursor.execute(
            "INSERT INTO account_consolidation_native_stages "
            "(preparation_id,participant_id,device_id,device_key,sync_id,session_id,sequence,"
            "receipt_id,stage_document,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(preparation_id,participant_id,device_id) DO UPDATE SET "
            "device_key=excluded.device_key,sync_id=excluded.sync_id,session_id=excluded.session_id,"
            "sequence=excluded.sequence,receipt_id=excluded.receipt_id,"
            "stage_document=excluded.stage_document,expires_at=excluded.expires_at",
            (
                evidence.operation_id,
                participant,
                device[0],
                device[1],
                sync_id,
                session,
                evidence.sequence,
                evidence.receipt_id,
                document,
                _iso(now + timedelta(minutes=5)),
            ),
        )


def resolve_verified_native_plan(cursor, operation_id, source, destination):
    """Require complete and matching stages on the serialized review cursor."""
    paired = {}
    bindings = []
    now = _iso()
    (server_id,) = cursor.execute(
        "SELECT server_id FROM account_consolidation_preparations WHERE id=?",
        (operation_id,),
    ).fetchone()
    for participant in (source, destination):
        known_devices = cursor.execute(
            "SELECT id,device_key,client_name FROM user_devices WHERE user_id=? "
            "ORDER BY id",
            (participant,),
        ).fetchall()
        native = {
            (identity, key, client)
            for identity, key, client in known_devices
            if client in NATIVE_CLIENT_NAMES or key not in _WEB_DEVICE_KEYS
        }
        if not native or any(
            not key
            or key.lower() in _LEGACY_DEVICE_KEYS
            or client not in NATIVE_CLIENT_NAMES
            for _, key, client in native
        ):
            return None
        sync_keys = {
            row[0]
            for row in cursor.execute(
                "SELECT device_id FROM account_sync_devices WHERE user_id=?",
                (participant,),
            )
        }
        device_sync_ids = {
            identity: _bound_sync_id(cursor, participant, identity, key, server_id)
            for identity, key, _ in native
        }
        if len(set(device_sync_ids.values())) != len(native) or sync_keys - set(
            device_sync_ids.values()
        ):
            return None
        for identity, key, client in sorted(native):
            sync_id = device_sync_ids[identity]
            stage = cursor.execute(
                "SELECT session_id,sequence,receipt_id,stage_document FROM "
                "account_consolidation_native_stages WHERE preparation_id=? "
                "AND participant_id=? AND device_id=? AND device_key=? AND sync_id=? AND expires_at>?",
                (operation_id, participant, identity, key, sync_id, now),
            ).fetchone()
            if not stage:
                return None
            session, sequence, receipt_id, document = stage
            if _registered_session(cursor, participant, session, now) != (
                identity,
                key,
                client,
            ) or _acknowledged_cursor(cursor, participant, sync_id) != (
                sequence,
                receipt_id,
            ):
                return None
            pair = paired.setdefault(key, {})
            pair[participant] = (client, document)
            bindings.append(
                (
                    participant,
                    identity,
                    key,
                    sync_id,
                    session,
                    sequence,
                    receipt_id,
                    document,
                )
            )
    devices = {}
    native_choices = {}
    for key, pair in sorted(paired.items()):
        if set(pair) != {source, destination} or pair[source] != pair[destination]:
            return None
        client, document = pair[source]
        stage = json.loads(document)
        devices[key] = {
            "client": client,
            "stageId": stage["stageId"],
            "inventoryDigest": stage["inventoryDigest"],
        }
        native_choices[key] = stage["collisions"]
    native_revision = hashlib.sha256(
        json.dumps(bindings, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return ReviewedPlan(
        native_revision=native_revision,
        server_changes=describe_server_transfer(cursor, source, destination),
        device_changes=devices,
        collision_choices={
            "server": {
                "favorite": "preserve-either-favorite",
                "playback": "retain-destination",
                "other": "retain-destination",
            },
            "native": native_choices,
        },
    )


def native_sync_is_staged(cursor, participant, sync_id, now):
    """Block a new sync write while its authenticated stage is still live."""
    return (
        cursor.execute(
            "SELECT 1 FROM account_consolidation_native_stages n "
            "JOIN account_consolidation_preparations p ON p.id=n.preparation_id "
            "JOIN user_sessions s ON s.id=n.session_id AND s.user_id=n.participant_id "
            "AND s.device_id=n.device_id "
            "JOIN user_devices d ON d.id=n.device_id AND d.user_id=n.participant_id "
            "AND d.device_key=n.device_key "
            "WHERE n.participant_id=? AND (n.sync_id=? OR n.device_key=?) AND n.expires_at>? "
            "AND p.cancelled_at IS NULL AND p.expires_at>? "
            "AND s.revoked_at IS NULL AND s.access_expires_at>? AND s.expires_at>? LIMIT 1",
            (participant, sync_id, sync_id, now, now, now, now),
        ).fetchone()
        is not None
    )
