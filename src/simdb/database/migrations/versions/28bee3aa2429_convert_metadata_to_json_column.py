"""convert_metadata_to_json_column

Revision ID: 28bee3aa2429
Revises: 9e9a4a7cd639
Create Date: 2026-02-26 17:01:30.925750

"""

import json
import pickle
from typing import Any, Sequence, Union

import numpy as np
import sqlalchemy as sa
from alembic import op
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

revision: str = "28bee3aa2429"
down_revision: Union[str, Sequence[str], None] = "9e9a4a7cd639"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# IMAS "empty" sentinels, copied here so this migration keeps its behaviour even if
# the application constants move.
_FLOAT_MISSING_VALUE = -9.0e40
_INT_MISSING_VALUE = -999999999

_NO_VALID_VALUE = object()
"""Marks a value ingest would not record: a NaN, +/-inf or IMAS empty number, or a
container holding only such values."""


def _is_valid(value: Any) -> Any:
    """Return whether a number, or each sample of a numeric array, is neither NaN,
    +/-inf nor IMAS empty."""
    if isinstance(value, int) or np.issubdtype(np.asarray(value).dtype, np.integer):
        return value != _INT_MISSING_VALUE
    return np.isfinite(value) & (value != _FLOAT_MISSING_VALUE)


def _valid_samples_range(value: np.ndarray) -> Any:
    """Return the min/max of a numeric array's valid samples, as Python ints or
    floats like ingest stores them."""
    valid = value[_is_valid(value)]
    if valid.size == 0:
        return _NO_VALID_VALUE
    return {"min": valid.min().item(), "max": valid.max().item()}


def _make_json_serializable(value: Any) -> Any:
    """Recursively convert a value to something JSON-serializable.

    Numeric numpy arrays are converted to Range dicts using the min and max of their
    valid samples. Other arrays, such as the list of IDS names, stay lists, as ingest
    keeps them. Values without a valid value become _NO_VALID_VALUE: they are left out
    of the dicts and lists that hold them, and a dict or list left empty by that
    becomes _NO_VALID_VALUE too.
    """
    if isinstance(value, np.generic):
        value = value.item()
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, float)):
        return value if _is_valid(value) else _NO_VALID_VALUE
    if isinstance(value, (list, tuple)):
        return _make_json_serializable(np.array(value))
    if isinstance(value, dict):
        items = ((str(k), _make_json_serializable(v)) for k, v in value.items())
        kept = {k: v for k, v in items if v is not _NO_VALID_VALUE}
        return kept if kept or not value else _NO_VALID_VALUE
    if isinstance(value, np.ndarray) and value.size > 0:
        if value.dtype.kind in "iuf":
            return _valid_samples_range(value)
        items = (_make_json_serializable(v) for v in value.tolist())
        kept = [v for v in items if v is not _NO_VALID_VALUE]
        return kept or _NO_VALID_VALUE
    return str(value)


def upgrade() -> None:
    """Upgrade schema."""
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    # Add metadata column only if it doesn't already exist (e.g. created via create_all)
    existing_columns = [col["name"] for col in inspector.get_columns("simulations")]
    if "metadata" not in existing_columns:
        if conn.dialect.name == "postgresql":
            op.add_column(
                "simulations",
                sa.Column(
                    "metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True
                ),
            )
        else:
            op.add_column(
                "simulations", sa.Column("metadata", sa.JSON(), nullable=True)
            )

    # Migrate existing data from metadata table if it still exists
    if "metadata" in inspector.get_table_names():
        result = conn.execute(text("SELECT DISTINCT sim_id FROM metadata"))
        sim_ids = [row[0] for row in result]

        for sim_id in sim_ids:
            meta_rows = conn.execute(
                text("SELECT element, value FROM metadata WHERE sim_id = :sim_id"),
                {"sim_id": sim_id},
            )

            meta_dict = {}
            for element, value in meta_rows:
                if value is not None:
                    try:
                        unpickled = (
                            pickle.loads(value)
                            if isinstance(value, (bytes, bytearray, memoryview))
                            else value
                        )
                    except Exception:
                        unpickled = repr(value)
                    serialized = _make_json_serializable(unpickled)
                    if serialized is _NO_VALID_VALUE:
                        # Ingest does not record empty values
                        continue
                    meta_dict[element] = serialized
                else:
                    meta_dict[element] = None

            if conn.dialect.name == "postgresql":
                conn.execute(
                    text(
                        "UPDATE simulations SET metadata = :metadata WHERE id = :sim_id"
                    ),
                    {"metadata": json.dumps(meta_dict), "sim_id": sim_id},
                )
            else:
                conn.execute(
                    text(
                        "UPDATE simulations SET metadata = :metadata WHERE id = :sim_id"
                    ),
                    {"metadata": json.dumps(meta_dict), "sim_id": sim_id},
                )

        op.drop_index("metadata_index", table_name="metadata")
        op.drop_index(op.f("ix_metadata_sim_id"), table_name="metadata")
        op.drop_table("metadata")


def downgrade() -> None:
    """Downgrade schema."""
    conn = op.get_bind()

    # Recreate metadata table
    op.create_table(
        "metadata",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sim_id", sa.Integer(), nullable=True),
        sa.Column("element", sa.String(length=250), nullable=False),
        sa.Column("value", sa.PickleType(), nullable=True),
        sa.ForeignKeyConstraint(
            ["sim_id"],
            ["simulations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_metadata_sim_id"), "metadata", ["sim_id"], unique=False)
    op.create_index("metadata_index", "metadata", ["sim_id", "element"], unique=True)

    # Migrate data back from JSON column to metadata table
    if conn.dialect.name == "postgresql":
        migration_query = text("""
            INSERT INTO metadata (sim_id, element, value)
            SELECT s.id, kv.key, kv.value::text
            FROM simulations s, json_each_text(s.metadata::json) kv
            WHERE s.metadata IS NOT NULL
        """)
        conn.execute(migration_query)
    else:
        result = conn.execute(
            text("SELECT id, metadata FROM simulations WHERE metadata IS NOT NULL")
        )
        for sim_id, metadata_json in result:
            if metadata_json:
                try:
                    meta_dict = json.loads(metadata_json)
                    for element, value in meta_dict.items():
                        # Pickle the value for storage
                        pickled_value = pickle.dumps(value, 0)
                        conn.execute(
                            text(
                                "INSERT INTO metadata (sim_id, element, value) "
                                "VALUES (:sim_id, :element, :value)"
                            ),
                            {
                                "sim_id": sim_id,
                                "element": element,
                                "value": pickled_value,
                            },
                        )
                except Exception:
                    pass

    op.drop_column("simulations", "metadata")
