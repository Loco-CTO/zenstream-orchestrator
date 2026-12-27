"""Internal review and approval gate for a coordinated account transfer."""

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from sqlite3 import Cursor

from app.account_consolidation_scope import require_current_preparation
from app.models.account import Account, _iso, _now


@dataclass(frozen=True)
class ReviewedPlan:
    """Normalized coordinator output. Native revision binds the verified device leases."""

    native_revision: str
    server_changes: dict
    device_changes: dict
    collision_choices: dict


# This resolver is supplied by the transfer coordinator. It reads verified
# reconciliation records inside the current transaction and returns None if
# any scope, device lease, queue or decision is incomplete. There is no HTTP
# resolver, no fallback, and no resolver that trusts preparation observations.
PlanResolver = Callable[[Cursor, str, str, str], ReviewedPlan | None]


class AccountConsolidationReview:
    def __init__(self, account: Account, resolve_plan: PlanResolver | None = None):
        if resolve_plan is None:
            from app.account_consolidation_devices import resolve_verified_native_plan

            resolve_plan = resolve_verified_native_plan
        self.account = account
        self.resolve_plan = resolve_plan

    def _document(self, cursor, operation_id, participant):
        source, destination, server = require_current_preparation(
            cursor, operation_id, participant, _iso()
        )
        plan = self.resolve_plan(cursor, operation_id, source, destination)
        if (
            not isinstance(plan, ReviewedPlan)
            or not isinstance(plan.native_revision, str)
            or not re.fullmatch(r"[a-f0-9]{64}", plan.native_revision)
        ):
            raise ValueError("Verified device and queue reconciliation is incomplete.")
        return json.dumps(
            {
                "version": 1,
                "operationId": operation_id,
                "sourceAccountId": source,
                "destinationAccountId": destination,
                "serverInstanceId": server,
                "nativeRevision": plan.native_revision,
                "serverChanges": plan.server_changes,
                "deviceChanges": plan.device_changes,
                "collisionChoices": plan.collision_choices,
            },
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    @staticmethod
    def _stored_review(cursor, operation_id, document):
        row = cursor.execute(
            "SELECT id,document FROM account_consolidation_reviews WHERE preparation_id=?",
            (operation_id,),
        ).fetchone()
        if row and row[1] != document:
            raise ValueError("The reviewed plan changed; start a new preparation.")
        return row[0] if row else None

    def review(self, operation_id, participant, session_token):
        """Publish the exact immutable decision only to a live participant."""
        with self.account.db.transaction() as cursor:
            self.account._require_consolidation_session(
                cursor, participant, session_token
            )
            document = self._document(cursor, operation_id, participant)
            review_id = self._stored_review(cursor, operation_id, document)
            review = json.loads(document)
            if review_id is None:
                if participant != review["sourceAccountId"]:
                    raise KeyError("Review not found.")
                review_id = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO account_consolidation_reviews(id,preparation_id,document) VALUES(?,?,?)",
                    (review_id, operation_id, document),
                )
        return {**review, "reviewId": review_id}

    def approve(self, operation_id, review_id, participant, session_token, password):
        """Reauthenticate the participant who independently accepts this review."""
        proof = self.account._management_proof(participant, password)
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        with self.account.db.transaction() as cursor:
            session = self.account._require_consolidation_session(
                cursor, participant, session_token
            )
            current_credentials = cursor.execute(
                "SELECT password,password_scheme FROM users WHERE id=? AND disabled=0",
                (participant,),
            ).fetchone()
            if current_credentials != proof:
                raise PermissionError("Current password is incorrect.")
            self._require_review(cursor, operation_id, review_id, participant)
            cursor.execute(
                "INSERT INTO account_consolidation_approvals(review_id,participant_id,session_id,expires_at) VALUES(?,?,?,?) "
                "ON CONFLICT(review_id,participant_id) DO UPDATE SET session_id=excluded.session_id,expires_at=excluded.expires_at",
                (review_id, participant, session, _iso(_now() + timedelta(minutes=5))),
            )

    def _require_review(self, cursor, operation_id, review_id, participant):
        document = self._document(cursor, operation_id, participant)
        stored_review_id = self._stored_review(cursor, operation_id, document)
        if stored_review_id is None or stored_review_id != review_id:
            raise ValueError("Review this exact plan before approving the transfer.")
        return json.loads(document)

    def require_approvals(
        self, cursor, operation_id, review_id, participant, session_token
    ):
        """Revalidate the two approvals on the same writer cursor as ownership changes."""
        if cursor is not getattr(self.account.db.write_local, "cursor", None):
            raise RuntimeError("A serialized account transaction is required.")
        self.account._require_consolidation_session(cursor, participant, session_token)
        review = self._require_review(cursor, operation_id, review_id, participant)
        if participant != review["sourceAccountId"]:
            raise PermissionError("Only the source account can start this transfer.")
        now = _iso()
        approvals = cursor.execute(
            "SELECT a.participant_id FROM account_consolidation_approvals a "
            "JOIN user_sessions s ON s.id=a.session_id AND s.user_id=a.participant_id "
            "WHERE a.review_id=? AND a.expires_at>? AND s.revoked_at IS NULL "
            "AND s.access_expires_at>? AND s.expires_at>?",
            (review_id, now, now, now),
        ).fetchall()
        expected = {(review["sourceAccountId"],), (review["destinationAccountId"],)}
        if set(approvals) != expected:
            raise PermissionError("Both participants must freshly approve this review.")
        return review
