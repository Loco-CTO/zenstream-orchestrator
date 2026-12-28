"""Verified device stages and the writer-side account consolidation resolver."""

import hashlib
import hmac
import json
from typing import Annotated, Literal
from uuid import UUID

from app.models.account import _iso
from app.models.playback_viewer import NATIVE_CLIENT_NAMES
from pydantic import BaseModel, ConfigDict, Field, RootModel

_WEB_DEVICE_KEYS = {"browser-ephemeral", "browser-server"}
_LEGACY_DEVICE_KEYS = _WEB_DEVICE_KEYS | {"legacy"}
_DESKTOP_CLIENT = "ZenStream Desktop"
_NativeIdentifier = Annotated[str, Field(min_length=1, max_length=200)]
_HexDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$", examples=["0" * 64])]
_CollisionChoices = dict[_NativeIdentifier, Literal["keep-source", "keep-destination"]]


class NativeRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    serverInstanceId: _NativeIdentifier
    deviceId: _NativeIdentifier
    stageId: UUID
    stageSecret: _HexDigest = Field(repr=False)


class NativeRecoveryStatus(BaseModel):
    version: Literal[1]
    state: Literal["pending", "cancelled", "expired"]
    operationId: UUID
    serverInstanceId: _NativeIdentifier
    destinationAccountId: _NativeIdentifier
    deviceId: _NativeIdentifier
    stageId: UUID


class NativeRecoveryCursor(BaseModel):
    deviceId: _NativeIdentifier
    sequence: int
    acknowledgedOperationId: UUID | None


class NativeRecoveryCommitted(BaseModel):
    version: Literal[1]
    state: Literal["committed"]
    operationId: UUID
    reviewId: UUID
    serverInstanceId: _NativeIdentifier
    sourceAccountId: _NativeIdentifier
    destinationAccountId: _NativeIdentifier
    deviceId: _NativeIdentifier
    stageId: UUID
    inventoryDigest: _HexDigest
    collisions: _CollisionChoices
    sourceCursor: NativeRecoveryCursor
    destinationCursor: NativeRecoveryCursor


class NativeRecoveryResponse(RootModel[NativeRecoveryCommitted | NativeRecoveryStatus]):
    pass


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


def _device_cursor(device_id, sequence, receipt_id):
    return {
        "deviceId": device_id,
        "sequence": sequence,
        "acknowledgedOperationId": receipt_id,
    }


def recover_native_plan(account, participant, token, operation_id, request):
    now = _iso()
    secret_hash = hashlib.sha256(bytes.fromhex(request.stageSecret)).hexdigest()
    stage_id = str(request.stageId)
    missing = "No matching recovery plan exists for this device."
    with account.db.transaction() as cursor:
        session = account._require_consolidation_session(cursor, participant, token)
        device = _registered_session(cursor, participant, session, now)
        if not device or device[1] != request.deviceId:
            raise KeyError(missing)
        if cursor.execute(
            "SELECT instance_id FROM offline_server WHERE id=1"
        ).fetchone() != (request.serverInstanceId,):
            raise KeyError(missing)
        commit = cursor.execute(
            "SELECT r.destination_id,r.server_id,n.secret_hash,n.document "
            "FROM account_consolidation_receipts r "
            "LEFT JOIN account_consolidation_native_receipts n ON "
            "n.preparation_id=r.preparation_id AND n.destination_device_id=? "
            "WHERE r.preparation_id=?",
            (device[0], operation_id),
        ).fetchone()
        if commit:
            if (
                commit[:2] != (participant, request.serverInstanceId)
                or not commit[2]
                or not hmac.compare_digest(commit[2], secret_hash)
            ):
                raise KeyError(missing)
            document = json.loads(commit[3])
            if document["stageId"] != stage_id or document["deviceId"] != device[1]:
                raise KeyError(missing)
            return document
        prepared = cursor.execute(
            "SELECT p.cancelled_at,p.expires_at,n.stage_document "
            "FROM account_consolidation_preparations p "
            "JOIN account_consolidation_native_stages n ON n.preparation_id=p.id "
            "AND n.participant_id=p.destination_id "
            "WHERE p.id=? AND p.destination_id=? AND p.server_id=? "
            "AND n.device_id=? AND n.device_key=?",
            (operation_id, participant, request.serverInstanceId, device[0], device[1]),
        ).fetchone()
        if not prepared:
            raise KeyError(missing)
        cancelled_at, expires_at, raw_stage = prepared
        stage = json.loads(raw_stage)
        if (
            stage["stageId"] != stage_id
            or not stage.get("secretHash")
            or not hmac.compare_digest(stage["secretHash"], secret_hash)
        ):
            raise KeyError(missing)
        state = (
            "cancelled"
            if cancelled_at
            else "expired"
            if expires_at <= now
            else "pending"
        )
        return {
            "version": 1,
            "state": state,
            "operationId": operation_id,
            "serverInstanceId": request.serverInstanceId,
            "destinationAccountId": participant,
            "deviceId": device[1],
            "stageId": stage_id,
        }
