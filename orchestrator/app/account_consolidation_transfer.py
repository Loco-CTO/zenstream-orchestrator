"""Read-only recovery of receipts for previously committed transfers."""

import json


class AccountConsolidationTransfer:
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
