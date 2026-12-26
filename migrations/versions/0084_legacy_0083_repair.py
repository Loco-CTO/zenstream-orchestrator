"""Reconcile provisional 0083 databases that predate the 0081 merge."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0084_legacy_0083_repair"
down_revision = "0083_subtitle_pending"
branch_labels = None
depends_on = None

_ACCOUNT_TABLES = {
    "account_consolidation_preparations": (
        {
            "id",
            "request_id",
            "server_id",
            "source_id",
            "destination_id",
            "created_at",
            "expires_at",
            "cancelled_at",
        },
        ["id"],
    ),
    "account_consolidation_observations": (
        {"preparation_id", "participant_id", "device_id", "observed_at"},
        ["preparation_id", "participant_id", "device_id"],
    ),
    "account_consolidation_epoch_snapshots": (
        {"preparation_id", "participant_id", "history_epoch", "privacy_epoch"},
        ["preparation_id", "participant_id"],
    ),
    "account_consolidation_sync_snapshots": (
        {"preparation_id", "participant_id", "device_id", "sequence"},
        ["preparation_id", "participant_id", "device_id"],
    ),
}


def _run_revision(filename):
    spec = importlib.util.spec_from_file_location(
        "_rc4_schema_compat", Path(__file__).with_name(filename)
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Required RC4 migration is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.upgrade()


def _require_table(inspector, name, columns, primary, integer_columns=frozenset()):
    if not inspector.has_table(name):
        raise RuntimeError(f"RC4 migration requires table {name}")
    found = {column["name"]: column for column in inspector.get_columns(name)}
    if (
        set(found) != columns
        or inspector.get_pk_constraint(name).get("constrained_columns") != primary
        or any(
            column["nullable"] for key, column in found.items() if key != "cancelled_at"
        )
        or any(
            not isinstance(
                column["type"], sa.Integer if key in integer_columns else sa.Text
            )
            for key, column in found.items()
        )
    ):
        raise RuntimeError(f"RC4 migration found incompatible table {name}")


def _require_checks(inspector, name, expected):
    checks = {
        "".join(check["sqltext"].lower().split())
        for check in inspector.get_check_constraints(name)
    }
    if not expected.issubset(checks):
        raise RuntimeError(f"RC4 migration found incompatible table {name}")


def _require_unique(inspector, name, column):
    if not any(
        item.get("column_names") == [column]
        for item in inspector.get_unique_constraints(name)
    ):
        raise RuntimeError(f"RC4 migration found incompatible table {name}")


def upgrade():
    # An old 0083 had a different parent and may have skipped the F-07 branch.
    # Do not synthesize a partially present schema or delete existing data.
    inspector = sa.inspect(op.get_bind())
    # Validate other historical tables before creating any missing tables.
    _run_revision("0082_subtitle_permissions.py")
    _require_table(
        inspector,
        "subtitle_pending_writes",
        {"destination", "operation_id", "kind", "state", "created_at", "metadata"},
        ["destination"],
        {"created_at"},
    )
    _require_table(
        inspector,
        "subtitle_write_history",
        {"operation_id", "entity_id", "source_id", "outcome", "finished_at"},
        ["operation_id"],
        {"finished_at"},
    )
    _require_unique(inspector, "subtitle_pending_writes", "operation_id")
    _require_checks(
        inspector,
        "subtitle_pending_writes",
        {"kindin('upload','download')", "statein('reserved','submitted')"},
    )
    _require_checks(
        inspector, "subtitle_write_history", {"outcomein('unconfirmed','failed')"}
    )
    present = {name for name in _ACCOUNT_TABLES if inspector.has_table(name)}
    if present and present != set(_ACCOUNT_TABLES):
        raise RuntimeError("RC4 account preparation schema is incomplete")
    if not present:
        _run_revision("0081_account_consolidation_preparation.py")
    inspector = sa.inspect(op.get_bind())
    for name, (columns, primary) in _ACCOUNT_TABLES.items():
        _require_table(
            inspector,
            name,
            columns,
            primary,
            columns & {"history_epoch", "privacy_epoch", "sequence"},
        )
        if name != "account_consolidation_preparations" and not any(
            fk.get("constrained_columns") == ["preparation_id"]
            and fk.get("referred_table") == "account_consolidation_preparations"
            and fk.get("referred_columns") == ["id"]
            and str(fk.get("options", {}).get("ondelete", "")).upper() == "CASCADE"
            for fk in inspector.get_foreign_keys(name)
        ):
            raise RuntimeError(f"RC4 migration found incompatible table {name}")
    _require_unique(inspector, "account_consolidation_preparations", "request_id")
    _require_checks(
        inspector, "account_consolidation_preparations", {"source_id<>destination_id"}
    )


def downgrade():
    # 0083 in the reconciled graph requires these tables. Never remove data here.
    pass
